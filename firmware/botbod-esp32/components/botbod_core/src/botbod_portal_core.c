/*
 * Copyright (c) BotBod Contributors
 * BotBod 免插线手机 SoftAP 配网门户纯 C 核心（防 XSS 网页渲染与 URL 表单严格校验）
 * SPDX-License-Identifier: Apache-2.0
 */

#include "botbod_core.h"

#include <ctype.h>
#include <stdio.h>
#include <string.h>

static void wipe_bytes(void *ptr, size_t len) {
    volatile uint8_t *p = (volatile uint8_t *)ptr;
    while (len--) {
        *p++ = 0u;
    }
}

void botbod_portal_wipe_form(botbod_portal_form_t *form) {
    if (form) {
        wipe_bytes(form, sizeof(*form));
    }
}

static bool append_raw(char *buf, size_t cap, size_t *pos, const char *s) {
    if (!s) {
        return true;
    }
    size_t n = strlen(s);
    if (*pos + n >= cap) {
        return false;
    }
    memcpy(buf + *pos, s, n);
    *pos += n;
    buf[*pos] = '\0';
    return true;
}

static bool append_html_escaped(char *buf, size_t cap, size_t *pos, const char *s) {
    if (!s) {
        return true;
    }
    for (const unsigned char *p = (const unsigned char *)s; *p; ++p) {
        const char *esc = NULL;
        switch (*p) {
        case '&': esc = "&amp;"; break;
        case '<': esc = "&lt;"; break;
        case '>': esc = "&gt;"; break;
        case '"': esc = "&quot;"; break;
        case '\'': esc = "&#39;"; break;
        default: break;
        }
        if (esc) {
            if (!append_raw(buf, cap, pos, esc)) {
                return false;
            }
        } else {
            if (*pos + 1u >= cap) {
                return false;
            }
            buf[(*pos)++] = (char)*p;
            buf[*pos] = '\0';
        }
    }
    return true;
}

size_t botbod_portal_render_html_lang(const char *node_id, const char *ap_ssid,
                                      const char *current_hub, bool is_en,
                                      char *out_buf, size_t cap) {
    if (!out_buf || cap < 512u) {
        return 0u;
    }
    size_t pos = 0u;
    out_buf[0] = '\0';

    const char *nid = (node_id && node_id[0]) ? node_id : "botbod-device";
    const char *ap = (ap_ssid && ap_ssid[0]) ? ap_ssid : "BotBod-Setup";
    const char *hub = (current_hub && current_hub[0]) ? current_hub : "auto";

    if (!append_raw(out_buf, cap, &pos,
            is_en
                ? "<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\">"
                  "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
                  "<title>BotBod Setup Portal</title><style>"
                  "body{font-family:system-ui,sans-serif;background:#0f172a;color:#f8fafc;margin:0;padding:16px}"
                  ".card{max-width:420px;margin:0 auto;background:#1e293b;border-radius:16px;padding:20px}"
                  ".top{display:flex;justify-content:space-between;align-items:center;margin-bottom:6px}"
                  ".lang{font-size:12px;color:#93c5fd;text-decoration:none}"
                  "h1{font-size:20px;margin:0}p{color:#94a3b8;font-size:13px;margin:0 0 14px}"
                  "label{display:block;font-size:13px;margin:10px 0 4px;color:#cbd5e1}"
                  "input{width:100%;box-sizing:border-box;padding:10px;border-radius:10px;border:1px solid #334155;background:#0f172a;color:#fff}"
                  "button{width:100%;margin-top:16px;padding:12px;border:0;border-radius:10px;background:#3b82f6;color:#fff;font-size:15px;font-weight:700}"
                  "</style></head><body><div class=\"card\"><div class=\"top\"><h1>BotBod Wi-Fi Setup</h1>"
                  "<a class=\"lang\" href=\"/?lang=zh\">简体中文</a></div><p>Device: "
                : "<!doctype html><html lang=\"zh-CN\"><head><meta charset=\"utf-8\">"
                  "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
                  "<title>BotBod 配网门户</title><style>"
                  "body{font-family:system-ui,sans-serif;background:#0f172a;color:#f8fafc;margin:0;padding:16px}"
                  ".card{max-width:420px;margin:0 auto;background:#1e293b;border-radius:16px;padding:20px}"
                  ".top{display:flex;justify-content:space-between;align-items:center;margin-bottom:6px}"
                  ".lang{font-size:12px;color:#93c5fd;text-decoration:none}"
                  "h1{font-size:20px;margin:0}p{color:#94a3b8;font-size:13px;margin:0 0 14px}"
                  "label{display:block;font-size:13px;margin:10px 0 4px;color:#cbd5e1}"
                  "input{width:100%;box-sizing:border-box;padding:10px;border-radius:10px;border:1px solid #334155;background:#0f172a;color:#fff}"
                  "button{width:100%;margin-top:16px;padding:12px;border:0;border-radius:10px;background:#3b82f6;color:#fff;font-size:15px;font-weight:700}"
                  "</style></head><body><div class=\"card\"><div class=\"top\"><h1>BotBod 手机免插线配网</h1>"
                  "<a class=\"lang\" href=\"/?lang=en\">English</a></div><p>设备：") ||
        !append_html_escaped(out_buf, cap, &pos, nid) ||
        !append_raw(out_buf, cap, &pos, is_en ? " · Hotspot: " : " · 热点：") ||
        !append_html_escaped(out_buf, cap, &pos, ap) ||
        !append_raw(out_buf, cap, &pos,
            is_en
                ? "</p><form method=\"POST\" action=\"/api/provision?lang=en\">"
                  "<label>2.4GHz Wi-Fi Name (SSID)</label>"
                  "<input name=\"ssid\" required maxlength=\"32\" placeholder=\"Home Wi-Fi SSID\">"
                  "<label>Wi-Fi Password (leave blank for open network)</label>"
                  "<input name=\"pass\" type=\"password\" maxlength=\"64\" placeholder=\"Wi-Fi password\">"
                  "<label>BotBod Hub URL (blank or auto for LAN mDNS discovery)</label>"
                  "<input name=\"hub_url\" maxlength=\"255\" value=\""
                : "</p><form method=\"POST\" action=\"/api/provision?lang=zh\">"
                  "<label>2.4GHz Wi-Fi 名称（SSID）</label>"
                  "<input name=\"ssid\" required maxlength=\"32\" placeholder=\"家里 Wi-Fi 名称\">"
                  "<label>Wi-Fi 密码（开放热点留空）</label>"
                  "<input name=\"pass\" type=\"password\" maxlength=\"64\" placeholder=\"Wi-Fi 密码\">"
                  "<label>BotBod 中枢地址（留空或 auto 自动 mDNS 发现）</label>"
                  "<input name=\"hub_url\" maxlength=\"255\" value=\"") ||
        !append_html_escaped(out_buf, cap, &pos, hub) ||
        !append_raw(out_buf, cap, &pos,
            is_en
                ? "\" placeholder=\"auto or https://hub.example.com\">"
                  "<label>Provisioning Token (bbsdk_ token from Console)</label>"
                  "<input name=\"token\" maxlength=\"63\" placeholder=\"bbsdk_...\">"
                  "<label>Bound Device ID (must match Console when using bbsdk_ token)</label>"
                  "<input name=\"device_id\" maxlength=\"128\" placeholder=\"Paste device_id or leave blank for default\">"
                  "<button type=\"submit\">Save &amp; Connect</button>"
                  "</form></div></body></html>"
                : "\" placeholder=\"auto 或 http://botbod.local:8080\">"
                  "<label>配网令牌（控制台生成的 bbsdk_ 令牌）</label>"
                  "<input name=\"token\" maxlength=\"63\" placeholder=\"bbsdk_...\">"
                  "<label>绑定设备编号（填写 bbsdk_ 令牌时须与控制台显示的设备编号一致）</label>"
                  "<input name=\"device_id\" maxlength=\"128\" placeholder=\"粘贴控制台显示的 device_id（或留空沿用本机默认编号）\">"
                  "<button type=\"submit\">保存并连接中枢</button>"
                  "</form></div></body></html>")) {
        out_buf[0] = '\0';
        return 0u;
    }
    return pos;
}

size_t botbod_portal_render_html(const char *node_id, const char *ap_ssid,
                                 const char *current_hub,
                                 char *out_buf, size_t cap) {
    return botbod_portal_render_html_lang(node_id, ap_ssid, current_hub, false, out_buf, cap);
}

static int hex_nibble(char c) {
    if (c >= '0' && c <= '9') return c - '0';
    if (c >= 'a' && c <= 'f') return 10 + (c - 'a');
    if (c >= 'A' && c <= 'F') return 10 + (c - 'A');
    return -1;
}

/* URL 百分号解码，支持 UTF-8 中文 SSID，严格拒绝非法转义与缓冲溢出 */
static bool url_decode_into(const char *src, size_t src_len, char *dst, size_t dst_cap) {
    if (!dst || dst_cap == 0u) {
        return false;
    }
    size_t w = 0u;
    for (size_t i = 0u; i < src_len; ++i) {
        char ch = src[i];
        unsigned char decoded = 0u;
        if (ch == '+') {
            decoded = ' ';
        } else if (ch == '%') {
            if (i + 2u >= src_len) {
                return false;
            }
            int hi = hex_nibble(src[i + 1u]);
            int lo = hex_nibble(src[i + 2u]);
            if (hi < 0 || lo < 0) {
                return false;
            }
            decoded = (unsigned char)((hi << 4) | lo);
            i += 2u;
        } else {
            decoded = (unsigned char)ch;
        }
        if (decoded == 0u) {
            return false;
        }
        if (w + 1u >= dst_cap) {
            return false;
        }
        dst[w++] = (char)decoded;
    }
    dst[w] = '\0';
    return true;
}

static bool has_ctrl_chars(const char *s) {
    const unsigned char *p = (const unsigned char *)s;
    for (size_t i = 0u; p[i] != '\0'; ++i) {
        if (p[i] < 0x20u || p[i] == 0x7Fu) {
            return true;
        }
    }
    return false;
}

static bool str_ieq(const char *a, const char *b) {
    while (*a && *b) {
        if (tolower((unsigned char)*a) != tolower((unsigned char)*b)) {
            return false;
        }
        a++;
        b++;
    }
    return *a == '\0' && *b == '\0';
}

static void set_err(char *buf, size_t cap, const char *msg) {
    if (buf && cap > 0u) {
        snprintf(buf, cap, "%s", msg ? msg : "invalid");
    }
}

bool botbod_portal_parse_urlencoded_lang(const char *body, size_t len, bool is_en,
                                         botbod_portal_form_t *out,
                                         char *err_buf, size_t err_cap) {
    if (!body || len == 0u || len > 2048u || !out) {
        set_err(err_buf, err_cap,
                is_en ? "Form payload is empty or too long" : "表单载荷为空或超长");
        return false;
    }
    botbod_portal_wipe_form(out);

    char raw_hub[BOTBOD_HUB_URL_MAX] = "";
    size_t i = 0u;
    while (i < len) {
        size_t start = i;
        while (i < len && body[i] != '&') {
            i++;
        }
        size_t seg_len = i - start;
        if (i < len && body[i] == '&') {
            i++;
        }
        if (seg_len == 0u) {
            continue;
        }

        const char *seg = body + start;
        const char *eq = memchr(seg, '=', seg_len);
        size_t klen = eq ? (size_t)(eq - seg) : seg_len;
        const char *vptr = eq ? (eq + 1) : "";
        size_t vlen = eq ? (seg_len - klen - 1u) : 0u;

        char key[32] = "";
        if (!url_decode_into(seg, klen, key, sizeof(key))) {
            botbod_portal_wipe_form(out);
            set_err(err_buf, err_cap,
                    is_en ? "Invalid form field encoding" : "字段名编码非法");
            return false;
        }

        if (strcmp(key, "ssid") == 0) {
            if (!url_decode_into(vptr, vlen, out->ssid, sizeof(out->ssid))) {
                botbod_portal_wipe_form(out);
                set_err(err_buf, err_cap,
                        is_en ? "Wi-Fi SSID is too long or invalid" : "Wi-Fi 名称超长或编码非法");
                return false;
            }
        } else if (strcmp(key, "pass") == 0 || strcmp(key, "password") == 0) {
            if (!url_decode_into(vptr, vlen, out->password, sizeof(out->password))) {
                botbod_portal_wipe_form(out);
                set_err(err_buf, err_cap,
                        is_en ? "Wi-Fi password is too long or invalid"
                              : "Wi-Fi 密码超长或编码非法");
                return false;
            }
        } else if (strcmp(key, "hub_url") == 0 || strcmp(key, "hub") == 0) {
            if (!url_decode_into(vptr, vlen, raw_hub, sizeof(raw_hub))) {
                botbod_portal_wipe_form(out);
                set_err(err_buf, err_cap,
                        is_en ? "Hub URL is too long or invalid" : "中枢地址超长或编码非法");
                return false;
            }
        } else if (strcmp(key, "token") == 0 || strcmp(key, "sdk_token") == 0) {
            if (!url_decode_into(vptr, vlen, out->sdk_token, sizeof(out->sdk_token))) {
                botbod_portal_wipe_form(out);
                set_err(err_buf, err_cap,
                        is_en ? "Provisioning token is too long or invalid"
                              : "配网令牌超长或编码非法");
                return false;
            }
        } else if (strcmp(key, "device_id") == 0) {
            if (!url_decode_into(vptr, vlen, out->device_id, sizeof(out->device_id))) {
                botbod_portal_wipe_form(out);
                set_err(err_buf, err_cap,
                        is_en ? "Device ID is too long or invalid" : "设备编号超长或编码非法");
                return false;
            }
        }
    }

    /* 1. 校验 Wi-Fi SSID 与密码 */
    size_t ssid_len = strlen(out->ssid);
    if (ssid_len < 1u || ssid_len > BOTBOD_SSID_MAX || has_ctrl_chars(out->ssid)) {
        botbod_portal_wipe_form(out);
        set_err(err_buf, err_cap,
                is_en ? "Please enter a valid Wi-Fi SSID (1..32 bytes)"
                      : "请填写合法的 Wi-Fi 名称（1..32 字节）");
        return false;
    }
    size_t pass_len = strlen(out->password);
    if (pass_len > 0u && (pass_len < 8u || pass_len > 63u || has_ctrl_chars(out->password))) {
        botbod_portal_wipe_form(out);
        set_err(err_buf, err_cap,
                is_en ? "Wi-Fi password must be empty (open network) or 8..63 characters"
                      : "Wi-Fi 密码须留空（开放热点）或为 8..63 位字符");
        return false;
    }

    /* 2. 校验中枢地址：留空或 auto 启用 mDNS 自动发现，否则规范化 URL */
    if (raw_hub[0] == '\0' || str_ieq(raw_hub, "auto")) {
        out->hub_auto = true;
        snprintf(out->hub_url, sizeof(out->hub_url), "auto");
    } else {
        char norm_host[BOTBOD_HOST_MAX + 1];
        if (!botbod_normalize_hub_url(raw_hub, out->hub_url, sizeof(out->hub_url),
                                      norm_host, sizeof(norm_host))) {
            botbod_portal_wipe_form(out);
            set_err(err_buf, err_cap,
                    is_en ? "Hub URL must be a valid http:// or https:// URL, or auto"
                          : "中枢地址必须为合法 http:// 或 https://，或填 auto");
            return false;
        }
        out->hub_auto = false;
    }

    /* 3. 可选令牌与设备 ID 校验 */
    if (out->sdk_token[0] != '\0' && !botbod_validate_bbsdk_token(out->sdk_token)) {
        botbod_portal_wipe_form(out);
        set_err(err_buf, err_cap,
                is_en ? "Provisioning token must be a valid bbsdk_ token from Console"
                      : "配网令牌须为控制台生成的 bbsdk_ 开头有效令牌");
        return false;
    }
    if (out->device_id[0] != '\0' && !botbod_validate_device_id(out->device_id)) {
        botbod_portal_wipe_form(out);
        set_err(err_buf, err_cap,
                is_en ? "Device ID may only contain letters, digits, and . _ : -"
                      : "设备编号仅允许字母、数字及 . _ : -");
        return false;
    }

    return true;
}

bool botbod_portal_parse_urlencoded(const char *body, size_t len,
                                    botbod_portal_form_t *out,
                                    char *err_buf, size_t err_cap) {
    return botbod_portal_parse_urlencoded_lang(body, len, false, out, err_buf, err_cap);
}
