#include "bbp_lite/bbp_json.h"

#include <string.h>

static int hex_digit_val(char ch) {
    if (ch >= '0' && ch <= '9') {
        return ch - '0';
    }
    if (ch >= 'a' && ch <= 'f') {
        return 10 + (ch - 'a');
    }
    if (ch >= 'A' && ch <= 'F') {
        return 10 + (ch - 'A');
    }
    return -1;
}

static bbp_err_t read_hex4(bbp_json_cursor_t *cur, uint32_t *out_val) {
    uint32_t v = 0U;
    size_t i = 0U;

    if (cur->pos + 4U > cur->len) {
        return BBP_ERR_INVALID_JSON;
    }
    for (i = 0U; i < 4U; i++) {
        int d = hex_digit_val(cur->src[cur->pos + i]);
        if (d < 0) {
            return BBP_ERR_INVALID_JSON;
        }
        v = (v << 4) | (uint32_t)d;
    }
    cur->pos += 4U;
    *out_val = v;
    return BBP_OK;
}

static size_t encode_utf8_cp(uint32_t cp, char out[4]) {
    if (cp <= 0x7FU) {
        out[0] = (char)cp;
        return 1U;
    }
    if (cp <= 0x7FFU) {
        out[0] = (char)(0xC0U | (cp >> 6));
        out[1] = (char)(0x80U | (cp & 0x3FU));
        return 2U;
    }
    if (cp <= 0xFFFFU) {
        out[0] = (char)(0xE0U | (cp >> 12));
        out[1] = (char)(0x80U | ((cp >> 6) & 0x3FU));
        out[2] = (char)(0x80U | (cp & 0x3FU));
        return 3U;
    }
    out[0] = (char)(0xF0U | (cp >> 18));
    out[1] = (char)(0x80U | ((cp >> 12) & 0x3FU));
    out[2] = (char)(0x80U | ((cp >> 6) & 0x3FU));
    out[3] = (char)(0x80U | (cp & 0x3FU));
    return 4U;
}

static bbp_err_t read_raw_utf8_seq(bbp_json_cursor_t *cur, char out[4], size_t *out_bytes) {
    uint8_t b0 = 0U;
    size_t need = 0U;
    size_t i = 0U;

    if (cur->pos >= cur->len) {
        return BBP_ERR_INVALID_JSON;
    }
    b0 = (uint8_t)cur->src[cur->pos];
    if (b0 < 0x20U) {
        /* RFC 8259 禁止字符串中出现未转义控制字符 */
        return BBP_ERR_INVALID_JSON;
    }
    if (b0 <= 0x7FU) {
        need = 1U;
    } else if (b0 >= 0xC2U && b0 <= 0xDFU) {
        need = 2U;
    } else if (b0 >= 0xE0U && b0 <= 0xEFU) {
        need = 3U;
    } else if (b0 >= 0xF0U && b0 <= 0xF4U) {
        need = 4U;
    } else {
        return BBP_ERR_INVALID_JSON;
    }

    if (cur->pos + need > cur->len) {
        return BBP_ERR_INVALID_JSON;
    }
    for (i = 0U; i < need; i++) {
        out[i] = cur->src[cur->pos + i];
    }
    if (bbp_utf8_validate(out, need, NULL) != BBP_OK) {
        return BBP_ERR_INVALID_JSON;
    }
    cur->pos += need;
    *out_bytes = need;
    return BBP_OK;
}

static bbp_err_t read_string_internal(bbp_json_cursor_t *cur,
                                      char *out_str,
                                      size_t out_cap,
                                      size_t *out_len,
                                      bool allow_truncate_scan,
                                      bool discard_output) {
    size_t written = 0U;
    bool overflow = false;
    bbp_err_t err = BBP_OK;

    if (cur == NULL || cur->src == NULL) {
        return BBP_ERR_INVALID_ARG;
    }
    if (!discard_output && (out_str == NULL || out_cap == 0U)) {
        return BBP_ERR_INVALID_ARG;
    }

    bbp_json_skip_ws(cur);
    if (cur->pos >= cur->len || cur->src[cur->pos] != '"') {
        return BBP_ERR_INVALID_JSON;
    }
    cur->pos += 1U;

    while (cur->pos < cur->len) {
        char ch = cur->src[cur->pos];
        if (ch == '"') {
            cur->pos += 1U;
            if (overflow) {
                if (out_str != NULL && out_cap > 0U) {
                    out_str[0] = '\0';
                }
                if (out_len != NULL) {
                    *out_len = written;
                }
                return BBP_ERR_BUFFER_TOO_SMALL;
            }
            if (out_str != NULL && out_cap > 0U) {
                out_str[written] = '\0';
            }
            if (out_len != NULL) {
                *out_len = written;
            }
            return BBP_OK;
        }

        if (ch == '\\') {
            char decoded[4];
            size_t decoded_len = 0U;

            cur->pos += 1U;
            if (cur->pos >= cur->len) {
                return BBP_ERR_INVALID_JSON;
            }
            char esc = cur->src[cur->pos];
            cur->pos += 1U;

            switch (esc) {
            case '"':
                decoded[0] = '"';
                decoded_len = 1U;
                break;
            case '\\':
                decoded[0] = '\\';
                decoded_len = 1U;
                break;
            case '/':
                decoded[0] = '/';
                decoded_len = 1U;
                break;
            case 'b':
                decoded[0] = '\b';
                decoded_len = 1U;
                break;
            case 'f':
                decoded[0] = '\f';
                decoded_len = 1U;
                break;
            case 'n':
                decoded[0] = '\n';
                decoded_len = 1U;
                break;
            case 'r':
                decoded[0] = '\r';
                decoded_len = 1U;
                break;
            case 't':
                decoded[0] = '\t';
                decoded_len = 1U;
                break;
            case 'u': {
                uint32_t u1 = 0U;
                err = read_hex4(cur, &u1);
                if (err != BBP_OK) {
                    return err;
                }
                if (u1 >= 0xDC00U && u1 <= 0xDFFFU) {
                    /* 孤立低代理项必须拒绝 */
                    return BBP_ERR_INVALID_JSON;
                }
                if (u1 >= 0xD800U && u1 <= 0xDBFFU) {
                    uint32_t u2 = 0U;
                    uint32_t cp = 0U;
                    if (cur->pos + 2U > cur->len ||
                        cur->src[cur->pos] != '\\' ||
                        cur->src[cur->pos + 1U] != 'u') {
                        /* 孤立高代理项必须拒绝 */
                        return BBP_ERR_INVALID_JSON;
                    }
                    cur->pos += 2U;
                    err = read_hex4(cur, &u2);
                    if (err != BBP_OK) {
                        return err;
                    }
                    if (u2 < 0xDC00U || u2 > 0xDFFFU) {
                        return BBP_ERR_INVALID_JSON;
                    }
                    cp = 0x10000U + (((u1 - 0xD800U) << 10) | (u2 - 0xDC00U));
                    decoded_len = encode_utf8_cp(cp, decoded);
                } else {
                    /* 不支持嵌入 NUL 字节，保持 C 字符串边界安全 */
                    if (u1 == 0U) {
                        return BBP_ERR_INVALID_JSON;
                    }
                    decoded_len = encode_utf8_cp(u1, decoded);
                }
                break;
            }
            default:
                return BBP_ERR_INVALID_JSON;
            }

            if (!discard_output && !overflow) {
                if (written + decoded_len < out_cap) {
                    memcpy(out_str + written, decoded, decoded_len);
                } else {
                    overflow = true;
                    out_str[0] = '\0';
                    if (!allow_truncate_scan) {
                        return BBP_ERR_BUFFER_TOO_SMALL;
                    }
                }
            }
            written += decoded_len;
        } else {
            char seq_buf[4];
            size_t seq_len = 0U;

            err = read_raw_utf8_seq(cur, seq_buf, &seq_len);
            if (err != BBP_OK) {
                return err;
            }
            if (!discard_output && !overflow) {
                if (written + seq_len < out_cap) {
                    memcpy(out_str + written, seq_buf, seq_len);
                } else {
                    overflow = true;
                    out_str[0] = '\0';
                    if (!allow_truncate_scan) {
                        return BBP_ERR_BUFFER_TOO_SMALL;
                    }
                }
            }
            written += seq_len;
        }
    }

    /* 未遇到闭合引号即到达末尾 */
    return BBP_ERR_INVALID_JSON;
}

bbp_err_t bbp_json_cursor_init(bbp_json_cursor_t *cur, const char *src, size_t len) {
    if (cur == NULL || src == NULL || len == 0U) {
        return BBP_ERR_INVALID_ARG;
    }
    cur->src = src;
    cur->len = len;
    cur->pos = 0U;
    cur->depth = 0U;
    return BBP_OK;
}

void bbp_json_skip_ws(bbp_json_cursor_t *cur) {
    if (cur == NULL || cur->src == NULL) {
        return;
    }
    while (cur->pos < cur->len) {
        char ch = cur->src[cur->pos];
        if (ch == ' ' || ch == '\t' || ch == '\n' || ch == '\r') {
            cur->pos += 1U;
        } else {
            break;
        }
    }
}

bbp_err_t bbp_json_peek_char(bbp_json_cursor_t *cur, char *out_ch) {
    if (cur == NULL || cur->src == NULL || out_ch == NULL) {
        return BBP_ERR_INVALID_ARG;
    }
    bbp_json_skip_ws(cur);
    if (cur->pos >= cur->len) {
        return BBP_ERR_INVALID_JSON;
    }
    *out_ch = cur->src[cur->pos];
    return BBP_OK;
}

bbp_err_t bbp_json_expect_char(bbp_json_cursor_t *cur, char expected) {
    if (cur == NULL || cur->src == NULL) {
        return BBP_ERR_INVALID_ARG;
    }
    bbp_json_skip_ws(cur);
    if (cur->pos >= cur->len || cur->src[cur->pos] != expected) {
        return BBP_ERR_INVALID_JSON;
    }
    cur->pos += 1U;
    return BBP_OK;
}

bbp_err_t bbp_json_read_string(bbp_json_cursor_t *cur,
                               char *out_str,
                               size_t out_cap,
                               size_t *out_len) {
    if (cur == NULL || cur->src == NULL || out_str == NULL || out_cap == 0U) {
        return BBP_ERR_INVALID_ARG;
    }
    return read_string_internal(cur, out_str, out_cap, out_len, true, false);
}

bbp_err_t bbp_json_read_string_exact(bbp_json_cursor_t *cur,
                                     char *out_str,
                                     size_t out_cap,
                                     size_t *out_len) {
    if (cur == NULL || cur->src == NULL || out_str == NULL || out_cap == 0U) {
        return BBP_ERR_INVALID_ARG;
    }
    return read_string_internal(cur, out_str, out_cap, out_len, false, false);
}

bbp_err_t bbp_json_read_u64(bbp_json_cursor_t *cur, uint64_t *out_val) {
    uint64_t val = 0U;
    char ch = '\0';

    if (cur == NULL || cur->src == NULL || out_val == NULL) {
        return BBP_ERR_INVALID_ARG;
    }

    bbp_json_skip_ws(cur);
    if (cur->pos >= cur->len) {
        return BBP_ERR_INVALID_JSON;
    }

    ch = cur->src[cur->pos];
    if (ch == '0') {
        cur->pos += 1U;
        /* 拒绝前导零数字如 012 或非整型后缀 . / e / E */
        if (cur->pos < cur->len) {
            char next = cur->src[cur->pos];
            if ((next >= '0' && next <= '9') || next == '.' || next == 'e' || next == 'E') {
                return BBP_ERR_INVALID_JSON;
            }
        }
        *out_val = 0U;
        return BBP_OK;
    }

    if (ch < '1' || ch > '9') {
        return BBP_ERR_INVALID_JSON;
    }

    while (cur->pos < cur->len) {
        ch = cur->src[cur->pos];
        if (ch >= '0' && ch <= '9') {
            uint64_t digit = (uint64_t)(ch - '0');
            if (val > (UINT64_MAX - digit) / 10ULL) {
                return BBP_ERR_INVALID_JSON;
            }
            val = val * 10ULL + digit;
            cur->pos += 1U;
        } else if (ch == '.' || ch == 'e' || ch == 'E') {
            /* 非负整数字段禁止小数或科学计数法 */
            return BBP_ERR_INVALID_JSON;
        } else {
            break;
        }
    }

    *out_val = val;
    return BBP_OK;
}

bbp_err_t bbp_json_read_bool(bbp_json_cursor_t *cur, bool *out_val) {
    if (cur == NULL || cur->src == NULL || out_val == NULL) {
        return BBP_ERR_INVALID_ARG;
    }
    bbp_json_skip_ws(cur);
    if (cur->pos + 4U <= cur->len && memcmp(cur->src + cur->pos, "true", 4U) == 0) {
        cur->pos += 4U;
        *out_val = true;
        return BBP_OK;
    }
    if (cur->pos + 5U <= cur->len && memcmp(cur->src + cur->pos, "false", 5U) == 0) {
        cur->pos += 5U;
        *out_val = false;
        return BBP_OK;
    }
    return BBP_ERR_INVALID_JSON;
}

static bbp_err_t skip_number(bbp_json_cursor_t *cur) {
    if (cur->pos < cur->len && cur->src[cur->pos] == '-') {
        cur->pos += 1U;
    }
    if (cur->pos >= cur->len) {
        return BBP_ERR_INVALID_JSON;
    }
    if (cur->src[cur->pos] == '0') {
        cur->pos += 1U;
        if (cur->pos < cur->len && cur->src[cur->pos] >= '0' && cur->src[cur->pos] <= '9') {
            return BBP_ERR_INVALID_JSON;
        }
    } else if (cur->src[cur->pos] >= '1' && cur->src[cur->pos] <= '9') {
        while (cur->pos < cur->len && cur->src[cur->pos] >= '0' && cur->src[cur->pos] <= '9') {
            cur->pos += 1U;
        }
    } else {
        return BBP_ERR_INVALID_JSON;
    }

    if (cur->pos < cur->len && cur->src[cur->pos] == '.') {
        cur->pos += 1U;
        if (cur->pos >= cur->len || cur->src[cur->pos] < '0' || cur->src[cur->pos] > '9') {
            return BBP_ERR_INVALID_JSON;
        }
        while (cur->pos < cur->len && cur->src[cur->pos] >= '0' && cur->src[cur->pos] <= '9') {
            cur->pos += 1U;
        }
    }

    if (cur->pos < cur->len && (cur->src[cur->pos] == 'e' || cur->src[cur->pos] == 'E')) {
        cur->pos += 1U;
        if (cur->pos < cur->len && (cur->src[cur->pos] == '+' || cur->src[cur->pos] == '-')) {
            cur->pos += 1U;
        }
        if (cur->pos >= cur->len || cur->src[cur->pos] < '0' || cur->src[cur->pos] > '9') {
            return BBP_ERR_INVALID_JSON;
        }
        while (cur->pos < cur->len && cur->src[cur->pos] >= '0' && cur->src[cur->pos] <= '9') {
            cur->pos += 1U;
        }
    }
    return BBP_OK;
}

bbp_err_t bbp_json_skip_value(bbp_json_cursor_t *cur) {
    char ch = '\0';
    bbp_err_t err = BBP_OK;

    if (cur == NULL || cur->src == NULL) {
        return BBP_ERR_INVALID_ARG;
    }

    bbp_json_skip_ws(cur);
    if (cur->pos >= cur->len) {
        return BBP_ERR_INVALID_JSON;
    }

    ch = cur->src[cur->pos];
    if (ch == '"') {
        return read_string_internal(cur, NULL, 0U, NULL, true, true);
    }
    if (ch == 't') {
        if (cur->pos + 4U <= cur->len && memcmp(cur->src + cur->pos, "true", 4U) == 0) {
            cur->pos += 4U;
            return BBP_OK;
        }
        return BBP_ERR_INVALID_JSON;
    }
    if (ch == 'f') {
        if (cur->pos + 5U <= cur->len && memcmp(cur->src + cur->pos, "false", 5U) == 0) {
            cur->pos += 5U;
            return BBP_OK;
        }
        return BBP_ERR_INVALID_JSON;
    }
    if (ch == 'n') {
        if (cur->pos + 4U <= cur->len && memcmp(cur->src + cur->pos, "null", 4U) == 0) {
            cur->pos += 4U;
            return BBP_OK;
        }
        return BBP_ERR_INVALID_JSON;
    }
    if (ch == '-' || (ch >= '0' && ch <= '9')) {
        return skip_number(cur);
    }
    if (ch == '{') {
        if (cur->depth >= BBP_JSON_MAX_DEPTH) {
            return BBP_ERR_INVALID_JSON;
        }
        cur->depth += 1U;
        cur->pos += 1U;
        bbp_json_skip_ws(cur);
        if (cur->pos < cur->len && cur->src[cur->pos] == '}') {
            cur->pos += 1U;
            cur->depth -= 1U;
            return BBP_OK;
        }
        for (;;) {
            err = read_string_internal(cur, NULL, 0U, NULL, true, true);
            if (err != BBP_OK) {
                return err;
            }
            err = bbp_json_expect_char(cur, ':');
            if (err != BBP_OK) {
                return err;
            }
            err = bbp_json_skip_value(cur);
            if (err != BBP_OK) {
                return err;
            }
            bbp_json_skip_ws(cur);
            if (cur->pos >= cur->len) {
                return BBP_ERR_INVALID_JSON;
            }
            if (cur->src[cur->pos] == ',') {
                cur->pos += 1U;
                continue;
            }
            if (cur->src[cur->pos] == '}') {
                cur->pos += 1U;
                cur->depth -= 1U;
                return BBP_OK;
            }
            return BBP_ERR_INVALID_JSON;
        }
    }
    if (ch == '[') {
        if (cur->depth >= BBP_JSON_MAX_DEPTH) {
            return BBP_ERR_INVALID_JSON;
        }
        cur->depth += 1U;
        cur->pos += 1U;
        bbp_json_skip_ws(cur);
        if (cur->pos < cur->len && cur->src[cur->pos] == ']') {
            cur->pos += 1U;
            cur->depth -= 1U;
            return BBP_OK;
        }
        for (;;) {
            err = bbp_json_skip_value(cur);
            if (err != BBP_OK) {
                return err;
            }
            bbp_json_skip_ws(cur);
            if (cur->pos >= cur->len) {
                return BBP_ERR_INVALID_JSON;
            }
            if (cur->src[cur->pos] == ',') {
                cur->pos += 1U;
                continue;
            }
            if (cur->src[cur->pos] == ']') {
                cur->pos += 1U;
                cur->depth -= 1U;
                return BBP_OK;
            }
            return BBP_ERR_INVALID_JSON;
        }
    }

    return BBP_ERR_INVALID_JSON;
}

static bbp_err_t compact_json_slice(const char *src,
                                      size_t slice_len,
                                      char *out_json,
                                      size_t out_cap,
                                      size_t *out_len) {
    size_t i = 0U;
    size_t out_pos = 0U;
    bool in_str = false;
    bool escaped = false;

    for (i = 0U; i < slice_len; i++) {
        char c = src[i];
        if (in_str) {
            if (out_pos + 1U >= out_cap) {
                out_json[0] = '\0';
                return BBP_ERR_BUFFER_TOO_SMALL;
            }
            out_json[out_pos++] = c;
            if (escaped) {
                escaped = false;
            } else if (c == '\\') {
                escaped = true;
            } else if (c == '"') {
                in_str = false;
            }
        } else {
            if (c == ' ' || c == '\t' || c == '\n' || c == '\r') {
                continue;
            }
            if (out_pos + 1U >= out_cap) {
                out_json[0] = '\0';
                return BBP_ERR_BUFFER_TOO_SMALL;
            }
            out_json[out_pos++] = c;
            if (c == '"') {
                in_str = true;
            }
        }
    }

    out_json[out_pos] = '\0';
    if (out_len != NULL) {
        *out_len = out_pos;
    }
    return BBP_OK;
}

bbp_err_t bbp_json_read_raw_object(bbp_json_cursor_t *cur,
                                   char *out_json,
                                   size_t out_cap,
                                   size_t *out_len) {
    size_t start_pos = 0U;
    size_t slice_len = 0U;
    bbp_err_t err = BBP_OK;

    if (cur == NULL || cur->src == NULL || out_json == NULL || out_cap == 0U) {
        return BBP_ERR_INVALID_ARG;
    }

    bbp_json_skip_ws(cur);
    if (cur->pos >= cur->len || cur->src[cur->pos] != '{') {
        return BBP_ERR_SCHEMA_MISMATCH;
    }

    start_pos = cur->pos;
    err = bbp_json_skip_value(cur);
    if (err != BBP_OK) {
        return err;
    }

    slice_len = cur->pos - start_pos;
    return compact_json_slice(cur->src + start_pos, slice_len, out_json, out_cap, out_len);
}

bbp_err_t bbp_json_expect_eof(bbp_json_cursor_t *cur) {
    if (cur == NULL || cur->src == NULL) {
        return BBP_ERR_INVALID_ARG;
    }
    bbp_json_skip_ws(cur);
    if (cur->pos != cur->len) {
        return BBP_ERR_INVALID_JSON;
    }
    return BBP_OK;
}

bbp_err_t bbp_json_writer_init(bbp_json_writer_t *w, char *buf, size_t cap) {
    if (w == NULL) {
        return BBP_ERR_INVALID_ARG;
    }
    if (buf == NULL || cap == 0U) {
        w->buf = NULL;
        w->cap = 0U;
        w->pos = 0U;
        w->err = BBP_ERR_INVALID_ARG;
        return BBP_ERR_INVALID_ARG;
    }
    w->buf = buf;
    w->cap = cap;
    w->pos = 0U;
    w->err = BBP_OK;
    w->buf[0] = '\0';
    return BBP_OK;
}

void bbp_json_write_raw(bbp_json_writer_t *w, const char *raw, size_t len) {
    if (w == NULL || w->err != BBP_OK) {
        return;
    }
    if (raw == NULL && len > 0U) {
        w->err = BBP_ERR_INVALID_ARG;
        return;
    }
    if (len >= w->cap || w->pos >= w->cap - len) {
        w->err = BBP_ERR_BUFFER_TOO_SMALL;
        return;
    }
    if (len > 0U) {
        memcpy(w->buf + w->pos, raw, len);
        w->pos += len;
    }
    w->buf[w->pos] = '\0';
}

void bbp_json_write_char(bbp_json_writer_t *w, char ch) {
    bbp_json_write_raw(w, &ch, 1U);
}

void bbp_json_write_escaped_str(bbp_json_writer_t *w, const char *str) {
    static const char hex_lut[] = "0123456789abcdef";
    size_t i = 0U;
    size_t len = 0U;

    if (w == NULL || w->err != BBP_OK) {
        return;
    }
    if (str == NULL) {
        w->err = BBP_ERR_INVALID_ARG;
        return;
    }

    len = strlen(str);
    bbp_json_write_char(w, '"');
    for (i = 0U; i < len && w->err == BBP_OK; i++) {
        unsigned char c = (unsigned char)str[i];
        switch (c) {
        case '"':
            bbp_json_write_raw(w, "\\\"", 2U);
            break;
        case '\\':
            bbp_json_write_raw(w, "\\\\", 2U);
            break;
        case '\b':
            bbp_json_write_raw(w, "\\b", 2U);
            break;
        case '\f':
            bbp_json_write_raw(w, "\\f", 2U);
            break;
        case '\n':
            bbp_json_write_raw(w, "\\n", 2U);
            break;
        case '\r':
            bbp_json_write_raw(w, "\\r", 2U);
            break;
        case '\t':
            bbp_json_write_raw(w, "\\t", 2U);
            break;
        default:
            if (c < 0x20U) {
                char esc[6];
                esc[0] = '\\';
                esc[1] = 'u';
                esc[2] = '0';
                esc[3] = '0';
                esc[4] = hex_lut[(c >> 4) & 0x0FU];
                esc[5] = hex_lut[c & 0x0FU];
                bbp_json_write_raw(w, esc, 6U);
            } else {
                bbp_json_write_char(w, (char)c);
            }
            break;
        }
    }
    bbp_json_write_char(w, '"');
}

void bbp_json_write_key(bbp_json_writer_t *w, const char *key, bool *need_comma) {
    if (w == NULL || w->err != BBP_OK) {
        return;
    }
    if (key == NULL) {
        w->err = BBP_ERR_INVALID_ARG;
        return;
    }
    if (need_comma != NULL && *need_comma) {
        bbp_json_write_char(w, ',');
    }
    bbp_json_write_escaped_str(w, key);
    bbp_json_write_char(w, ':');
    if (w->err == BBP_OK && need_comma != NULL) {
        *need_comma = true;
    }
}

void bbp_json_write_kv_str(bbp_json_writer_t *w, const char *key, const char *val, bool *need_comma) {
    if (w == NULL || w->err != BBP_OK) {
        return;
    }
    if (key == NULL || val == NULL) {
        w->err = BBP_ERR_INVALID_ARG;
        return;
    }
    bbp_json_write_key(w, key, need_comma);
    bbp_json_write_escaped_str(w, val);
}

void bbp_json_write_kv_u64(bbp_json_writer_t *w, const char *key, uint64_t val, bool *need_comma) {
    char num_buf[24];
    size_t idx = sizeof(num_buf);

    if (w == NULL || w->err != BBP_OK) {
        return;
    }
    if (key == NULL) {
        w->err = BBP_ERR_INVALID_ARG;
        return;
    }
    bbp_json_write_key(w, key, need_comma);
    if (w->err != BBP_OK) {
        return;
    }
    if (val == 0U) {
        bbp_json_write_char(w, '0');
        return;
    }
    while (val > 0U && idx > 0U) {
        idx -= 1U;
        num_buf[idx] = (char)('0' + (val % 10ULL));
        val /= 10ULL;
    }
    bbp_json_write_raw(w, num_buf + idx, sizeof(num_buf) - idx);
}

void bbp_json_write_kv_bool(bbp_json_writer_t *w, const char *key, bool val, bool *need_comma) {
    if (w == NULL || w->err != BBP_OK) {
        return;
    }
    if (key == NULL) {
        w->err = BBP_ERR_INVALID_ARG;
        return;
    }
    bbp_json_write_key(w, key, need_comma);
    if (w->err != BBP_OK) {
        return;
    }
    if (val) {
        bbp_json_write_raw(w, "true", 4U);
    } else {
        bbp_json_write_raw(w, "false", 5U);
    }
}

void bbp_json_write_kv_raw(bbp_json_writer_t *w, const char *key, const char *raw_json, bool *need_comma) {
    if (w == NULL || w->err != BBP_OK) {
        return;
    }
    if (key == NULL || raw_json == NULL) {
        w->err = BBP_ERR_INVALID_ARG;
        return;
    }
    bbp_json_write_key(w, key, need_comma);
    if (w->err != BBP_OK) {
        return;
    }
    bbp_json_write_raw(w, raw_json, strlen(raw_json));
}

void bbp_json_write_kv_compact_raw(bbp_json_writer_t *w, const char *key, const char *raw_json, bool *need_comma) {
    size_t i = 0U;
    size_t len = 0U;
    bool in_str = false;
    bool escaped = false;

    if (w == NULL || w->err != BBP_OK) {
        return;
    }
    if (key == NULL || raw_json == NULL) {
        w->err = BBP_ERR_INVALID_ARG;
        return;
    }
    bbp_json_write_key(w, key, need_comma);
    if (w->err != BBP_OK) {
        return;
    }
    len = strlen(raw_json);
    for (i = 0U; i < len && w->err == BBP_OK; i++) {
        char c = raw_json[i];
        if (in_str) {
            bbp_json_write_char(w, c);
            if (escaped) {
                escaped = false;
            } else if (c == '\\') {
                escaped = true;
            } else if (c == '"') {
                in_str = false;
            }
        } else {
            if (c == ' ' || c == '\t' || c == '\n' || c == '\r') {
                continue;
            }
            bbp_json_write_char(w, c);
            if (c == '"') {
                in_str = true;
            }
        }
    }
}
