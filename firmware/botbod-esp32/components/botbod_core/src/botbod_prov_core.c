/*
 * Copyright (c) BotBod Contributors
 * BotBod 纯自主串口配网、五大参数调校与免蓝牙自激活核心状态机（线程安全）
 * SPDX-License-Identifier: Apache-2.0
 */

#include "botbod_core.h"

#include <ctype.h>
#include <errno.h>
#include <limits.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#ifdef ESP_PLATFORM
#include "freertos/FreeRTOS.h"
#include "freertos/semphr.h"
#else
#include <pthread.h>
#endif

#define BOTBOD_NVS_KEY_HUB_URL    "bb_hub_url"
#define BOTBOD_NVS_KEY_SDK_TOKEN  "bb_sdk_tok"
#define BOTBOD_NVS_KEY_DEVICE_ID  "bb_device_id"
#define BOTBOD_NVS_KEY_WIFI_SSID  "bb_wifi_ssid"
#define BOTBOD_NVS_KEY_WIFI_PASS  "bb_wifi_pass"
#define BOTBOD_NVS_KEY_BRIGHTNESS "bb_bright"
#define BOTBOD_NVS_KEY_SLEEP      "bb_sleep"
#define BOTBOD_NVS_KEY_VOLUME     "bb_volume"
#define BOTBOD_NVS_KEY_SPEAKER    "bb_speaker"
#define BOTBOD_NVS_KEY_MIC_GAIN   "bb_mic_gain"
#define BOTBOD_NVS_KEY_AVATAR     "bb_avatar"
#define BOTBOD_NVS_KEY_DND        "bb_dnd"
#define BOTBOD_NVS_KEY_LANG       "bb_lang"
#define BOTBOD_NVS_KEY_MIC_MUTE   "bb_mic_mute"
#define BOTBOD_TOKEN_PREFIX       "bbsdk_"
#define BOTBOD_TOKEN_PREFIX_LEN   6u

static const uint32_t k_backoff_ms[] = {2000u, 4000u, 8000u, 30000u, 60000u};

static const botbod_prov_ops_t *s_ops = NULL;
static char s_pending_ssid[BOTBOD_SSID_MAX + 1];
static char s_pending_pass[BOTBOD_PASS_MAX + 1];
static bool s_auth_stopped = false;
static uint32_t s_backoff_idx = 0;

/* 内置默认调参兜底值（主机测试或未注册硬件回调时仍可完整回读闭环） */
static int s_fb_brightness = 80;
static int s_fb_sleep = 300;
static int s_fb_volume = 75;
static bool s_fb_speaker = true;
static int s_fb_mic_gain = 24;
static char s_fb_avatar_pack[BOTBOD_AVATAR_PACK_MAX] = "starling-fluff";
static bool s_fb_approval_preview = false;
static bool s_fb_dnd = false;
static bool s_fb_mic_muted = false;
static char s_fb_lang[8] = "zh";

#ifdef ESP_PLATFORM
static StaticSemaphore_t s_prov_mutex_buf;
static SemaphoreHandle_t s_prov_mutex = NULL;

void botbod_prov_early_init(void) {
    if (!s_prov_mutex) {
        s_prov_mutex = xSemaphoreCreateMutexStatic(&s_prov_mutex_buf);
    }
}

static void prov_lock(void) {
    if (!s_prov_mutex) {
        botbod_prov_early_init();
    }
    if (s_prov_mutex) {
        xSemaphoreTake(s_prov_mutex, portMAX_DELAY);
    }
}

static void prov_unlock(void) {
    if (s_prov_mutex) {
        xSemaphoreGive(s_prov_mutex);
    }
}
#else
static pthread_mutex_t s_prov_mutex = PTHREAD_MUTEX_INITIALIZER;

void botbod_prov_early_init(void) {}

static void prov_lock(void) {
    pthread_mutex_lock(&s_prov_mutex);
}

static void prov_unlock(void) {
    pthread_mutex_unlock(&s_prov_mutex);
}
#endif

static void wipe_mem(void *ptr, size_t len) {
    volatile uint8_t *p = (volatile uint8_t *)ptr;
    while (len--) {
        *p++ = 0u;
    }
}

static void copy_cstr_bounded(char *dst, size_t cap, const char *src) {
    if (!dst || cap == 0u) {
        return;
    }
    if (!src) {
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

/* 独立零依赖 SHA-256（仅用于安全日志脱敏指纹） */
typedef struct {
    uint32_t state[8];
    uint64_t bitlen;
    uint8_t data[64];
    size_t datalen;
} bb_sha256_ctx_t;

static const uint32_t k_sha256[64] = {
    0x428a2f98u, 0x71374491u, 0xb5c0fbcfu, 0xe9b5dba5u, 0x3956c25bu, 0x59f111f1u,
    0x923f82a4u, 0xab1c5ed5u, 0xd807aa98u, 0x12835b01u, 0x243185beu, 0x550c7dc3u,
    0x72be5d74u, 0x80deb1feu, 0x9bdc06a7u, 0xc19bf174u, 0xe49b69c1u, 0xefbe4786u,
    0x0fc19dc6u, 0x240ca1ccu, 0x2de92c6fu, 0x4a7484aau, 0x5cb0a9dcu, 0x76f988dau,
    0x983e5152u, 0xa831c66du, 0xb00327c8u, 0xbf597fc7u, 0xc6e00bf3u, 0xd5a79147u,
    0x06ca6351u, 0x14292967u, 0x27b70a85u, 0x2e1b2138u, 0x4d2c6dfcu, 0x53380d13u,
    0x650a7354u, 0x766a0abbu, 0x81c2c92eu, 0x92722c85u, 0xa2bfe8a1u, 0xa81a664bu,
    0xc24b8b70u, 0xc76c51a3u, 0xd192e819u, 0xd6990624u, 0xf40e3585u, 0x106aa070u,
    0x19a4c116u, 0x1e376c08u, 0x2748774cu, 0x34b0bcb5u, 0x391c0cb3u, 0x4ed8aa4au,
    0x5b9cca4fu, 0x682e6ff3u, 0x748f82eeu, 0x78a5636fu, 0x84c87814u, 0x8cc70208u,
    0x90befffau, 0xa4506cebu, 0xbef9a3f7u, 0xc67178f2u};

static inline uint32_t rotr32(uint32_t x, uint32_t n) {
    return (x >> n) | (x << (32u - n));
}

static void sha256_transform(bb_sha256_ctx_t *ctx, const uint8_t data[64]) {
    uint32_t m[64];
    for (int i = 0, j = 0; i < 16; ++i, j += 4) {
        m[i] = ((uint32_t)data[j] << 24) | ((uint32_t)data[j + 1] << 16) |
               ((uint32_t)data[j + 2] << 8) | ((uint32_t)data[j + 3]);
    }
    for (int i = 16; i < 64; ++i) {
        uint32_t s0 = rotr32(m[i - 15], 7) ^ rotr32(m[i - 15], 18) ^ (m[i - 15] >> 3);
        uint32_t s1 = rotr32(m[i - 2], 17) ^ rotr32(m[i - 2], 19) ^ (m[i - 2] >> 10);
        m[i] = m[i - 16] + s0 + m[i - 7] + s1;
    }
    uint32_t a = ctx->state[0], b = ctx->state[1], c = ctx->state[2], d = ctx->state[3];
    uint32_t e = ctx->state[4], f = ctx->state[5], g = ctx->state[6], h = ctx->state[7];
    for (int i = 0; i < 64; ++i) {
        uint32_t s1 = rotr32(e, 6) ^ rotr32(e, 11) ^ rotr32(e, 25);
        uint32_t ch = (e & f) ^ ((~e) & g);
        uint32_t t1 = h + s1 + ch + k_sha256[i] + m[i];
        uint32_t s0 = rotr32(a, 2) ^ rotr32(a, 13) ^ rotr32(a, 22);
        uint32_t maj = (a & b) ^ (a & c) ^ (b & c);
        uint32_t t2 = s0 + maj;
        h = g; g = f; f = e; e = d + t1;
        d = c; c = b; b = a; a = t1 + t2;
    }
    ctx->state[0] += a; ctx->state[1] += b; ctx->state[2] += c; ctx->state[3] += d;
    ctx->state[4] += e; ctx->state[5] += f; ctx->state[6] += g; ctx->state[7] += h;
}

static void sha256_calc(const uint8_t *buf, size_t len, uint8_t digest[32]) {
    bb_sha256_ctx_t ctx;
    ctx.datalen = 0;
    ctx.bitlen = 0;
    ctx.state[0] = 0x6a09e667u; ctx.state[1] = 0xbb67ae85u;
    ctx.state[2] = 0x3c6ef372u; ctx.state[3] = 0xa54ff53au;
    ctx.state[4] = 0x510e527fu; ctx.state[5] = 0x9b05688cu;
    ctx.state[6] = 0x1f83d9abu; ctx.state[7] = 0x5be0cd19u;
    for (size_t i = 0; i < len; ++i) {
        ctx.data[ctx.datalen++] = buf[i];
        if (ctx.datalen == 64) {
            sha256_transform(&ctx, ctx.data);
            ctx.bitlen += 512;
            ctx.datalen = 0;
        }
    }
    ctx.bitlen += (uint64_t)ctx.datalen * 8u;
    size_t i = ctx.datalen;
    ctx.data[i++] = 0x80;
    if (i > 56) {
        while (i < 64) ctx.data[i++] = 0;
        sha256_transform(&ctx, ctx.data);
        i = 0;
    }
    while (i < 56) ctx.data[i++] = 0;
    for (int k = 7; k >= 0; --k) {
        ctx.data[56 + (7 - k)] = (uint8_t)((ctx.bitlen >> (k * 8)) & 0xffu);
    }
    sha256_transform(&ctx, ctx.data);
    for (int k = 0; k < 8; ++k) {
        digest[k * 4 + 0] = (uint8_t)((ctx.state[k] >> 24) & 0xffu);
        digest[k * 4 + 1] = (uint8_t)((ctx.state[k] >> 16) & 0xffu);
        digest[k * 4 + 2] = (uint8_t)((ctx.state[k] >> 8) & 0xffu);
        digest[k * 4 + 3] = (uint8_t)(ctx.state[k] & 0xffu);
    }
}

void botbod_prov_set_ops(const botbod_prov_ops_t *ops) {
    prov_lock();
    s_ops = ops;
    prov_unlock();
}

void botbod_prov_reset_state(void) {
    prov_lock();
    wipe_mem(s_pending_ssid, sizeof(s_pending_ssid));
    wipe_mem(s_pending_pass, sizeof(s_pending_pass));
    s_auth_stopped = false;
    s_backoff_idx = 0;
    s_fb_brightness = 80;
    s_fb_sleep = 300;
    s_fb_volume = 75;
    s_fb_speaker = true;
    s_fb_mic_gain = 24;
    snprintf(s_fb_avatar_pack, sizeof(s_fb_avatar_pack), "starling-fluff");
    s_fb_approval_preview = false;
    s_fb_dnd = false;
    snprintf(s_fb_lang, sizeof(s_fb_lang), "zh");
    prov_unlock();
}

void botbod_token_fingerprint(const char *secret, unsigned *out_len,
                              char out_hex[9]) {
    size_t len = secret ? strlen(secret) : 0u;
    if (out_len) {
        *out_len = (unsigned)len;
    }
    uint8_t digest[32];
    sha256_calc((const uint8_t *)(secret ? secret : ""), len, digest);
    snprintf(out_hex, 9u, "%02x%02x%02x%02x",
             digest[0], digest[1], digest[2], digest[3]);
}

bool botbod_validate_bbsdk_token(const char *token) {
    if (!token) {
        return false;
    }
    size_t len = strlen(token);
    if (len < 10u || len >= BOTBOD_TOKEN_MAX) {
        return false;
    }
    if (strncmp(token, BOTBOD_TOKEN_PREFIX, BOTBOD_TOKEN_PREFIX_LEN) != 0) {
        return false;
    }
    for (size_t i = BOTBOD_TOKEN_PREFIX_LEN; i < len; ++i) {
        unsigned char c = (unsigned char)token[i];
        bool ok = isalnum(c) || c == '.' || c == '_' || c == '~' ||
                  c == '+' || c == '/' || c == '-';
        if (!ok) {
            return false;
        }
    }
    return true;
}

bool botbod_validate_device_id(const char *device_id) {
    if (!device_id) {
        return false;
    }
    size_t len = strlen(device_id);
    if (len < 1u || len > BOTBOD_NODE_ID_MAX) {
        return false;
    }
    for (size_t i = 0; i < len; ++i) {
        unsigned char c = (unsigned char)device_id[i];
        bool ok = isalnum(c) || c == '.' || c == '_' || c == ':' || c == '-';
        if (!ok) {
            return false;
        }
    }
    return true;
}

static bool valid_wifi_text_ctrl(const char *s, size_t min_bytes, size_t max_bytes) {
    if (!s) {
        return false;
    }
    size_t len = strlen(s);
    if (len < min_bytes || len > max_bytes) {
        return false;
    }
    const unsigned char *p = (const unsigned char *)s;
    for (size_t i = 0; i < len; ++i) {
        unsigned char c = p[i];
        if (c < 0x20u || c == 0x7Fu) {
            return false;
        }
        if (c == 0xC2u && (i + 1u) < len && p[i + 1u] >= 0x80u && p[i + 1u] <= 0x9Fu) {
            return false;
        }
    }
    return true;
}

/* 严格解析有符号整数（拒绝小数、前导垃圾、尾随字符与范围越界） */
static bool parse_strict_int(const char *s, int min_v, int max_v, int *out) {
    if (!s || !s[0] || !out) {
        return false;
    }
    for (const char *p = s; *p; ++p) {
        if (!isdigit((unsigned char)*p)) {
            return false;
        }
    }
    errno = 0;
    char *endp = NULL;
    long v = strtol(s, &endp, 10);
    if (errno != 0 || !endp || *endp != '\0' || v < (long)min_v || v > (long)max_v) {
        return false;
    }
    *out = (int)v;
    return true;
}

static bool parse_strict_bool(const char *s, bool *out) {
    if (!s || !out) {
        return false;
    }
    if (strcmp(s, "1") == 0 || strcmp(s, "true") == 0 || strcmp(s, "on") == 0) {
        *out = true;
        return true;
    }
    if (strcmp(s, "0") == 0 || strcmp(s, "false") == 0 || strcmp(s, "off") == 0) {
        *out = false;
        return true;
    }
    return false;
}

bool botbod_normalize_hub_url(const char *raw_url, char *out_url, size_t url_cap,
                              char *out_host, size_t host_cap) {
    if (!raw_url || !out_url || url_cap < 16u || !out_host || host_cap < 4u) {
        return false;
    }
    while (*raw_url && isspace((unsigned char)*raw_url)) {
        raw_url++;
    }
    size_t raw_len = strlen(raw_url);
    while (raw_len > 0 && isspace((unsigned char)raw_url[raw_len - 1])) {
        raw_len--;
    }
    if (raw_len == 0 || raw_len >= BOTBOD_HUB_URL_MAX) {
        return false;
    }
    char buf[BOTBOD_HUB_URL_MAX];
    memcpy(buf, raw_url, raw_len);
    buf[raw_len] = '\0';

    const char *scheme = NULL;
    const char *authority = NULL;
    if (strncmp(buf, "https://", 8) == 0) {
        scheme = "https";
        authority = buf + 8;
    } else if (strncmp(buf, "http://", 7) == 0) {
        scheme = "http";
        authority = buf + 7;
    } else {
        return false;
    }

    for (const char *p = authority; *p; ++p) {
        unsigned char c = (unsigned char)*p;
        if (c <= 0x20u || c == 0x7fu || c == '@' || c == '\\' || c == '"' || c == '\'') {
            return false;
        }
    }

    const char *slash = strchr(authority, '/');
    size_t auth_len = slash ? (size_t)(slash - authority) : strlen(authority);
    if (auth_len == 0 || auth_len >= BOTBOD_HOST_MAX) {
        return false;
    }

    char auth_copy[BOTBOD_HOST_MAX + 1];
    memcpy(auth_copy, authority, auth_len);
    auth_copy[auth_len] = '\0';

    char host_only[BOTBOD_HOST_MAX + 1];
    int port = -1;
    if (auth_copy[0] == '[') {
        char *rb = strchr(auth_copy, ']');
        if (!rb || rb == auth_copy + 1) {
            return false;
        }
        size_t hlen = (size_t)(rb - auth_copy - 1);
        if (hlen >= sizeof(host_only)) {
            return false;
        }
        memcpy(host_only, auth_copy + 1, hlen);
        host_only[hlen] = '\0';
        if (rb[1] == ':') {
            char *endp = NULL;
            long pv = strtol(rb + 2, &endp, 10);
            if (!endp || *endp != '\0' || pv < 1 || pv > 65535) {
                return false;
            }
            port = (int)pv;
        } else if (rb[1] != '\0') {
            return false;
        }
    } else {
        char *colon = strchr(auth_copy, ':');
        if (colon) {
            if (strchr(colon + 1, ':') != NULL) {
                return false;
            }
            size_t hlen = (size_t)(colon - auth_copy);
            if (hlen == 0 || hlen >= sizeof(host_only)) {
                return false;
            }
            memcpy(host_only, auth_copy, hlen);
            host_only[hlen] = '\0';
            char *endp = NULL;
            long pv = strtol(colon + 1, &endp, 10);
            if (!endp || *endp != '\0' || pv < 1 || pv > 65535) {
                return false;
            }
            port = (int)pv;
        } else {
            size_t len = strlen(auth_copy);
            if (len >= sizeof(host_only)) {
                len = sizeof(host_only) - 1u;
            }
            memcpy(host_only, auth_copy, len);
            host_only[len] = '\0';
        }
    }

    for (char *p = host_only; *p; ++p) {
        *p = (char)tolower((unsigned char)*p);
        unsigned char c = (unsigned char)*p;
        bool valid = isalnum(c) || c == '.' || c == '-' || c == ':';
        if (!valid) {
            return false;
        }
    }
    if (strlen(host_only) == 0 || strlen(host_only) >= host_cap) {
        return false;
    }

    int written;
    if (port > 0) {
        bool ipv6 = strchr(host_only, ':') != NULL;
        written = ipv6 ? snprintf(out_url, url_cap, "%s://[%s]:%d", scheme, host_only, port)
                       : snprintf(out_url, url_cap, "%s://%s:%d", scheme, host_only, port);
    } else {
        bool ipv6 = strchr(host_only, ':') != NULL;
        written = ipv6 ? snprintf(out_url, url_cap, "%s://[%s]", scheme, host_only)
                       : snprintf(out_url, url_cap, "%s://%s", scheme, host_only);
    }
    if (written < 0 || (size_t)written >= url_cap) {
        return false;
    }
    size_t out_hlen = strlen(host_only);
    if (out_hlen >= host_cap) {
        out_hlen = host_cap - 1u;
    }
    memcpy(out_host, host_only, out_hlen);
    out_host[out_hlen] = '\0';
    return true;
}

bool botbod_build_bbp_ws_url(const char *hub_url, char *out_ws_url, size_t cap) {
    if (!hub_url || !out_ws_url || cap < 24u) {
        return false;
    }
    int n = -1;
    if (strncmp(hub_url, "https://", 8) == 0) {
        n = snprintf(out_ws_url, cap, "wss://%s/ws/bbp-lite/v1", hub_url + 8);
    } else if (strncmp(hub_url, "http://", 7) == 0) {
        n = snprintf(out_ws_url, cap, "ws://%s/ws/bbp-lite/v1", hub_url + 7);
    } else {
        return false;
    }
    return n > 0 && (size_t)n < cap;
}

bool botbod_serial_handle_oversize_line(const char *prefix, char *reply_buf,
                                        size_t reply_cap) {
    if (!prefix || !reply_buf || reply_cap < 32u) {
        return false;
    }
    if (*prefix == '>') {
        prefix++;
    }
    if (strncmp(prefix, "wifi.ssid=", 10) == 0) {
        snprintf(reply_buf, reply_cap, "@wifi.ssid error invalid");
        return true;
    }
    if (strncmp(prefix, "wifi.pass=", 10) == 0) {
        snprintf(reply_buf, reply_cap, "@wifi.pass error invalid");
        return true;
    }
    if (strncmp(prefix, "botbod_device_id=", 17) == 0) {
        snprintf(reply_buf, reply_cap, "@botbod_device_id error invalid");
        return true;
    }
    if (strncmp(prefix, "botbod_hub=", 11) == 0) {
        snprintf(reply_buf, reply_cap, "@botbod_hub error invalid");
        return true;
    }
    if (strncmp(prefix, "botbod_token=", 13) == 0) {
        snprintf(reply_buf, reply_cap, "@botbod_token error invalid");
        return true;
    }
    return false;
}

static void save_int_nvs(const botbod_prov_ops_t *ops, const char *key, int val) {
    if (ops && ops->nvs_set_str) {
        char buf[24];
        snprintf(buf, sizeof(buf), "%d", val);
        ops->nvs_set_str(key, buf);
    }
}

bool botbod_serial_handle_line(const char *line, char *reply_buf,
                               size_t reply_cap) {
    if (!line || !reply_buf || reply_cap < 32u) {
        return false;
    }
    reply_buf[0] = '\0';

    while (*line == ' ' || *line == '\t') {
        line++;
    }
    if (*line == '>') {
        line++;
    }
    char cmd[1024];
    size_t len = strlen(line);
    while (len > 0 && (line[len - 1] == '\r' || line[len - 1] == '\n')) {
        len--;
    }
    /* Wi-Fi 名称与口令允许合法尾随空格，仅对其它指令裁剪尾随空格与制表符 */
    bool preserve_trailing_ws =
        (len >= 10u && (strncmp(line, "wifi.ssid=", 10) == 0 ||
                        strncmp(line, "wifi.pass=", 10) == 0));
    if (!preserve_trailing_ws) {
        while (len > 0 && (line[len - 1] == ' ' || line[len - 1] == '\t')) {
            len--;
        }
    }
    if (len == 0) {
        return false;
    }
    if (len >= sizeof(cmd)) {
        return botbod_serial_handle_oversize_line(line, reply_buf, reply_cap);
    }
    memcpy(cmd, line, len);
    cmd[len] = '\0';

    prov_lock();
    const botbod_prov_ops_t *ops = s_ops;

    if (strcmp(cmd, "version") == 0) {
        const char *ver = (ops && ops->firmware_version) ? ops->firmware_version() : "0.3.0";
        snprintf(reply_buf, reply_cap, "@version %s", ver);
        prov_unlock();
        return true;
    }

    if (strcmp(cmd, "status") == 0) {
        bool wifi_ok = (ops && ops->wifi_is_connected) ? ops->wifi_is_connected() : false;
        bool ws_ok = (ops && ops->ws_is_connected) ? ops->ws_is_connected() : false;
        bool prov_ok = (ops && ops->is_provisioned) ? ops->is_provisioned() : false;
        const char *nid = (ops && ops->node_id) ? ops->node_id() : "botbod-device";
        const char *bid = (ops && ops->board_id) ? ops->board_id() : "botbod-waveshare-s3-175c";
        int br = (ops && ops->on_brightness_get) ? ops->on_brightness_get() : s_fb_brightness;
        int slp = (ops && ops->on_sleep_get) ? ops->on_sleep_get() : s_fb_sleep;
        int vol = (ops && ops->on_volume_get) ? ops->on_volume_get() : s_fb_volume;
        bool spk = (ops && ops->on_speaker_get) ? ops->on_speaker_get() : s_fb_speaker;
        int mg = (ops && ops->on_mic_gain_get) ? ops->on_mic_gain_get() : s_fb_mic_gain;
        const char *apack = (ops && ops->on_avatar_pack_get) ? ops->on_avatar_pack_get() : s_fb_avatar_pack;
        const char *outfit_id = (ops && ops->on_outfit_id_get) ? ops->on_outfit_id_get() : "default";
        bool dnd = (ops && ops->on_dnd_get) ? ops->on_dnd_get() : s_fb_dnd;
        bool mic_muted = (ops && ops->on_mic_mute_get) ? ops->on_mic_mute_get() : s_fb_mic_muted;
        const char *lang = (ops && ops->on_lang_get) ? ops->on_lang_get() : s_fb_lang;
        char hub[BOTBOD_HUB_URL_MAX] = "";
        if (ops && ops->nvs_get_str) {
            ops->nvs_get_str(BOTBOD_NVS_KEY_HUB_URL, hub, sizeof(hub));
        }
        char active_bot[BOTBOD_BOT_ID_MAX + 1] = "";
        botbod_ui_get_active_bot(active_bot, sizeof(active_bot), NULL, 0);
        snprintf(reply_buf, reply_cap,
                 "@status {\"node_id\":\"%s\",\"board\":\"%s\",\"protocol\":\"bbp_lite\","
                 "\"wifi\":%s,\"ws\":%s,\"provisioned\":%s,\"hub\":\"%s\","
                 "\"active_bot\":\"%s\",\"avatar_pack\":\"%s\",\"outfit_id\":\"%s\","
                 "\"dnd\":%s,\"mic_muted\":%s,\"lang\":\"%s\","
                 "\"device\":{\"brightness\":%d,\"sleep\":%d,\"volume\":%d,"
                 "\"speaker\":%s,\"mic_gain\":%d}}",
                 nid, bid,
                 wifi_ok ? "true" : "false",
                 ws_ok ? "true" : "false",
                 prov_ok ? "true" : "false",
                 hub,
                 active_bot,
                 apack ? apack : "starling-fluff",
                 (outfit_id && outfit_id[0]) ? outfit_id : "default",
                 dnd ? "true" : "false",
                 mic_muted ? "true" : "false",
                 (lang && lang[0]) ? lang : "zh",
                 br, slp, vol, spk ? "true" : "false", mg);
        prov_unlock();
        return true;
    }

    if (strncmp(cmd, "wifi.ssid=", 10) == 0) {
        const char *val = cmd + 10;
        if (!valid_wifi_text_ctrl(val, 1u, BOTBOD_SSID_MAX)) {
            snprintf(reply_buf, reply_cap, "@wifi.ssid error invalid");
            prov_unlock();
            return true;
        }
        copy_cstr_bounded(s_pending_ssid, sizeof(s_pending_ssid), val);
        wipe_mem(s_pending_pass, sizeof(s_pending_pass));
        if (ops && ops->nvs_set_str) {
            ops->nvs_set_str(BOTBOD_NVS_KEY_WIFI_SSID, s_pending_ssid);
        }
        snprintf(reply_buf, reply_cap, "@wifi.ssid ok");
        prov_unlock();
        return true;
    }

    if (strncmp(cmd, "wifi.pass=", 10) == 0) {
        const char *val = cmd + 10;
        size_t vlen = strlen(val);
        bool ok = (vlen == 0u) || valid_wifi_text_ctrl(val, 8u, BOTBOD_PASS_MAX - 1u);
        if (!ok) {
            snprintf(reply_buf, reply_cap, "@wifi.pass error invalid");
            prov_unlock();
            return true;
        }
        copy_cstr_bounded(s_pending_pass, sizeof(s_pending_pass), val);
        if (ops && ops->nvs_set_str) {
            ops->nvs_set_str(BOTBOD_NVS_KEY_WIFI_PASS, s_pending_pass);
        }
        snprintf(reply_buf, reply_cap, "@wifi.pass ok");
        prov_unlock();
        return true;
    }

    if (strcmp(cmd, "wifi.connect") == 0) {
        char ssid[BOTBOD_SSID_MAX + 1] = "";
        char pass[BOTBOD_PASS_MAX + 1] = "";
        if (s_pending_ssid[0] != '\0') {
            copy_cstr_bounded(ssid, sizeof(ssid), s_pending_ssid);
            copy_cstr_bounded(pass, sizeof(pass), s_pending_pass);
            wipe_mem(s_pending_pass, sizeof(s_pending_pass));
        } else if (ops && ops->nvs_get_str) {
            ops->nvs_get_str(BOTBOD_NVS_KEY_WIFI_SSID, ssid, sizeof(ssid));
            ops->nvs_get_str(BOTBOD_NVS_KEY_WIFI_PASS, pass, sizeof(pass));
        }
        if (ssid[0] == '\0') {
            snprintf(reply_buf, reply_cap, "@wifi.connect error no_ssid");
            prov_unlock();
            return true;
        }
        s_auth_stopped = false;
        s_backoff_idx = 0;
        prov_unlock();

        if (ops && ops->wake_device) {
            ops->wake_device();
        }
        if (ops && ops->apply_wifi) {
            ops->apply_wifi(ssid, pass);
        }
        wipe_mem(pass, sizeof(pass));
        if (ops && ops->kick_activate) {
            ops->kick_activate();
        }
        snprintf(reply_buf, reply_cap, "@wifi.connect ok");
        return true;
    }

    if (strncmp(cmd, "botbod_device_id=", 17) == 0) {
        const char *did = cmd + 17;
        if (!botbod_validate_device_id(did)) {
            snprintf(reply_buf, reply_cap, "@botbod_device_id error invalid");
            prov_unlock();
            return true;
        }
        if (ops && ops->nvs_set_str && !ops->nvs_set_str(BOTBOD_NVS_KEY_DEVICE_ID, did)) {
            snprintf(reply_buf, reply_cap, "@botbod_device_id error storage");
            prov_unlock();
            return true;
        }
        if (ops && ops->on_device_id_set) {
            ops->on_device_id_set(did);
        }
        if (ops && ops->is_provisioned && ops->is_provisioned() && ops->clear_pairing) {
            ops->clear_pairing();
        }
        s_auth_stopped = false;
        s_backoff_idx = 0;
        prov_unlock();
        if (ops && ops->kick_activate) {
            ops->kick_activate();
        }
        snprintf(reply_buf, reply_cap, "@botbod_device_id ok");
        return true;
    }

    if (strncmp(cmd, "botbod_hub=", 11) == 0) {
        const char *raw_hub = cmd + 11;
        char norm_url[BOTBOD_HUB_URL_MAX];
        char norm_host[BOTBOD_HOST_MAX + 1];
        bool is_auto = (strcmp(raw_hub, "auto") == 0 || strcmp(raw_hub, "AUTO") == 0);
        if (is_auto) {
            snprintf(norm_url, sizeof(norm_url), "auto");
        } else if (!botbod_normalize_hub_url(raw_hub, norm_url, sizeof(norm_url),
                                             norm_host, sizeof(norm_host))) {
            snprintf(reply_buf, reply_cap, "@botbod_hub error invalid");
            prov_unlock();
            return true;
        }
        if (ops && ops->nvs_set_str && !ops->nvs_set_str(BOTBOD_NVS_KEY_HUB_URL, norm_url)) {
            snprintf(reply_buf, reply_cap, "@botbod_hub error storage");
            prov_unlock();
            return true;
        }
        if (ops && ops->is_provisioned && ops->is_provisioned() && ops->clear_pairing) {
            ops->clear_pairing();
        }
        s_auth_stopped = false;
        s_backoff_idx = 0;
        prov_unlock();
        if (ops && ops->kick_activate) {
            ops->kick_activate();
        }
        snprintf(reply_buf, reply_cap, "@botbod_hub ok");
        return true;
    }

    if (strcmp(cmd, "hub.discover") == 0) {
        bool (*discover_fn)(char *, size_t) = ops ? ops->discover_hub_mdns : NULL;
        prov_unlock();
        char found_url[BOTBOD_HUB_URL_MAX] = "";
        char norm_url[BOTBOD_HUB_URL_MAX] = "";
        char norm_host[BOTBOD_HOST_MAX + 1] = "";
        if (discover_fn && discover_fn(found_url, sizeof(found_url)) &&
            botbod_normalize_hub_url(found_url, norm_url, sizeof(norm_url),
                                     norm_host, sizeof(norm_host))) {
            snprintf(reply_buf, reply_cap, "@hub.discover ok %s", norm_url);
            return true;
        }
        if (botbod_mdns_format_fallback_url(BOTBOD_MDNS_DEFAULT_HOST,
                                            BOTBOD_MDNS_DEFAULT_PORT,
                                            norm_url, sizeof(norm_url))) {
            snprintf(reply_buf, reply_cap, "@hub.discover fallback %s", norm_url);
            return true;
        }
        snprintf(reply_buf, reply_cap, "@hub.discover error unavailable");
        return true;
    }

    if (strcmp(cmd, "portal.start") == 0) {
        bool (*start_fn)(void) = ops ? ops->start_softap_portal : NULL;
        prov_unlock();
        if (!start_fn) {
            snprintf(reply_buf, reply_cap, "@portal.start error unsupported");
            return true;
        }
        snprintf(reply_buf, reply_cap, "%s",
                 start_fn() ? "@portal.start ok" : "@portal.start error failed");
        return true;
    }

    if (strcmp(cmd, "portal.stop") == 0) {
        void (*stop_fn)(void) = ops ? ops->stop_softap_portal : NULL;
        prov_unlock();
        if (stop_fn) {
            stop_fn();
        }
        snprintf(reply_buf, reply_cap, "@portal.stop ok");
        return true;
    }

    if (strncmp(cmd, "botbod_token=", 13) == 0) {
        const char *tok = cmd + 13;
        if (!botbod_validate_bbsdk_token(tok)) {
            snprintf(reply_buf, reply_cap, "@botbod_token error invalid");
            prov_unlock();
            return true;
        }
        if (ops && ops->nvs_set_str && !ops->nvs_set_str(BOTBOD_NVS_KEY_SDK_TOKEN, tok)) {
            snprintf(reply_buf, reply_cap, "@botbod_token error storage");
            prov_unlock();
            return true;
        }
        if (ops && ops->is_provisioned && ops->is_provisioned() && ops->clear_pairing) {
            ops->clear_pairing();
        }
        s_auth_stopped = false;
        s_backoff_idx = 0;
        prov_unlock();
        if (ops && ops->kick_activate) {
            ops->kick_activate();
        }
        snprintf(reply_buf, reply_cap, "@botbod_token ok");
        return true;
    }

    /* 五大持久化设备设置指令（严格对齐 web/device-settings.js 的 cmd <k>=<v> -> ok/error 契约） */
    if (strncmp(cmd, "brightness=", 11) == 0) {
        const char *raw = cmd + 11;
        int pct = 0;
        if (!parse_strict_int(raw, 10, 100, &pct)) {
            snprintf(reply_buf, reply_cap, "cmd brightness=%s -> error", raw);
            prov_unlock();
            return true;
        }
        s_fb_brightness = pct;
        save_int_nvs(ops, BOTBOD_NVS_KEY_BRIGHTNESS, pct);
        if (ops && ops->on_brightness_set) {
            ops->on_brightness_set(pct);
        }
        snprintf(reply_buf, reply_cap, "cmd brightness=%d -> ok", pct);
        prov_unlock();
        return true;
    }

    if (strncmp(cmd, "sleep=", 6) == 0) {
        const char *raw = cmd + 6;
        int sec = 0;
        if (!parse_strict_int(raw, 0, 3600, &sec)) {
            snprintf(reply_buf, reply_cap, "cmd sleep=%s -> error", raw);
            prov_unlock();
            return true;
        }
        s_fb_sleep = sec;
        save_int_nvs(ops, BOTBOD_NVS_KEY_SLEEP, sec);
        if (ops && ops->on_sleep_set) {
            ops->on_sleep_set(sec);
        }
        snprintf(reply_buf, reply_cap, "cmd sleep=%d -> ok", sec);
        prov_unlock();
        return true;
    }

    if (strncmp(cmd, "volume=", 7) == 0) {
        const char *raw = cmd + 7;
        int pct = 0;
        if (!parse_strict_int(raw, 0, 100, &pct)) {
            snprintf(reply_buf, reply_cap, "cmd volume=%s -> error", raw);
            prov_unlock();
            return true;
        }
        s_fb_volume = pct;
        save_int_nvs(ops, BOTBOD_NVS_KEY_VOLUME, pct);
        if (ops && ops->on_volume_set) {
            ops->on_volume_set(pct);
        }
        snprintf(reply_buf, reply_cap, "cmd volume=%d -> ok", pct);
        prov_unlock();
        return true;
    }

    if (strncmp(cmd, "speaker=", 8) == 0) {
        const char *raw = cmd + 8;
        bool on = false;
        if (!parse_strict_bool(raw, &on)) {
            snprintf(reply_buf, reply_cap, "cmd speaker=%s -> error", raw);
            prov_unlock();
            return true;
        }
        s_fb_speaker = on;
        save_int_nvs(ops, BOTBOD_NVS_KEY_SPEAKER, on ? 1 : 0);
        if (ops && ops->on_speaker_set) {
            ops->on_speaker_set(on);
        }
        snprintf(reply_buf, reply_cap, "cmd speaker=%d -> ok", on ? 1 : 0);
        prov_unlock();
        return true;
    }

    if (strncmp(cmd, "mic_gain=", 9) == 0) {
        const char *raw = cmd + 9;
        int db = 0;
        if (!parse_strict_int(raw, 0, 36, &db)) {
            snprintf(reply_buf, reply_cap, "cmd mic_gain=%s -> error", raw);
            prov_unlock();
            return true;
        }
        s_fb_mic_gain = db;
        save_int_nvs(ops, BOTBOD_NVS_KEY_MIC_GAIN, db);
        if (ops && ops->on_mic_gain_set) {
            ops->on_mic_gain_set(db);
        }
        snprintf(reply_buf, reply_cap, "cmd mic_gain=%d -> ok", db);
        prov_unlock();
        return true;
    }

    if (strncmp(cmd, "mic_mute=", 9) == 0) {
        const char *raw = cmd + 9;
        bool muted = false;
        if (!parse_strict_bool(raw, &muted)) {
            snprintf(reply_buf, reply_cap, "cmd mic_mute=%s -> error", raw);
            prov_unlock();
            return true;
        }
        s_fb_mic_muted = muted;
        save_int_nvs(ops, BOTBOD_NVS_KEY_MIC_MUTE, muted ? 1 : 0);
        if (ops && ops->on_mic_mute_set) {
            ops->on_mic_mute_set(muted);
        }
        snprintf(reply_buf, reply_cap, "cmd mic_mute=%d -> ok", muted ? 1 : 0);
        prov_unlock();
        return true;
    }

    /* 扩展持久化设置：夜间免打扰开关（dnd）与圆屏界面语言（lang=zh|en） */
    if (strncmp(cmd, "dnd=", 4) == 0) {
        const char *raw = cmd + 4;
        bool on = false;
        if (!parse_strict_bool(raw, &on)) {
            snprintf(reply_buf, reply_cap, "cmd dnd=%s -> error", raw);
            prov_unlock();
            return true;
        }
        s_fb_dnd = on;
        save_int_nvs(ops, BOTBOD_NVS_KEY_DND, on ? 1 : 0);
        if (ops && ops->on_dnd_set) {
            ops->on_dnd_set(on);
        }
        snprintf(reply_buf, reply_cap, "cmd dnd=%d -> ok", on ? 1 : 0);
        prov_unlock();
        return true;
    }

    if (strncmp(cmd, "lang=", 5) == 0) {
        const char *raw = cmd + 5;
        /* 支持标准 BCP-47 代码（如 zh/zh-CN/zh_Hans/en/en-US/EN_gb），归一化为固件短码 */
        char norm[16] = "";
        size_t rlen = strlen(raw);
        if (rlen >= 2u && rlen < sizeof(norm)) {
            char c0 = (char)tolower((unsigned char)raw[0]);
            char c1 = (char)tolower((unsigned char)raw[1]);
            bool sep_ok = (rlen == 2u || raw[2] == '-' || raw[2] == '_');
            bool chars_ok = true;
            for (size_t k = 0u; k < rlen; ++k) {
                unsigned char ch = (unsigned char)raw[k];
                if (!isalnum(ch) && ch != '-' && ch != '_') {
                    chars_ok = false;
                    break;
                }
            }
            if (chars_ok && sep_ok && c0 == 'z' && c1 == 'h') {
                copy_cstr_bounded(norm, sizeof(norm), "zh");
            } else if (chars_ok && sep_ok && c0 == 'e' && c1 == 'n') {
                copy_cstr_bounded(norm, sizeof(norm), "en");
            }
        }
        if (norm[0] == '\0') {
            snprintf(reply_buf, reply_cap, "cmd lang=%s -> error", raw);
            prov_unlock();
            return true;
        }
        if (ops && ops->on_lang_set && !ops->on_lang_set(norm)) {
            snprintf(reply_buf, reply_cap, "cmd lang=%s -> error", raw);
            prov_unlock();
            return true;
        }
        copy_cstr_bounded(s_fb_lang, sizeof(s_fb_lang), norm);
        if (ops && ops->nvs_set_str) {
            ops->nvs_set_str(BOTBOD_NVS_KEY_LANG, s_fb_lang);
        }
        snprintf(reply_buf, reply_cap, "cmd lang=%s -> ok", s_fb_lang);
        prov_unlock();
        return true;
    }

    /* 视网膜超清形象扩展指令（avatar.motion.*） */
    if (strcmp(cmd, "avatar.motion.status") == 0) {
        const char *cur = (ops && ops->on_avatar_pack_get) ? ops->on_avatar_pack_get() : s_fb_avatar_pack;
        bool hd_ok = (ops && ops->on_avatar_hd_ready) ? ops->on_avatar_hd_ready() : true;
        snprintf(reply_buf, reply_cap,
                 "@avatar.motion.status {\"pack\":\"%s\",\"hd_ready\":%s,\"fps\":30,\"approval\":%s}",
                 cur ? cur : "starling-fluff",
                 hd_ok ? "true" : "false",
                 s_fb_approval_preview ? "true" : "false");
        prov_unlock();
        return true;
    }

    if (strcmp(cmd, "avatar.motion.packs") == 0) {
        snprintf(reply_buf, reply_cap,
                 "@avatar.motion.packs [\"starling-fluff\",\"bod-capsule-3d\",\"botbod-pixel\"]");
        prov_unlock();
        return true;
    }

    if (strncmp(cmd, "avatar.motion.select=", 21) == 0) {
        const char *pack = cmd + 21;
        if (strcmp(pack, "starling-fluff") != 0 &&
            strcmp(pack, "bod-capsule-3d") != 0 &&
            strcmp(pack, "botbod-pixel") != 0) {
            snprintf(reply_buf, reply_cap, "@avatar.motion.select error unknown_pack");
            prov_unlock();
            return true;
        }
        /* 先校验下层外观包真实切换成功，失败（如未刷 bb_media 切 3D）严禁污染 NVS */
        if (ops && ops->on_avatar_pack_set && !ops->on_avatar_pack_set(pack)) {
            snprintf(reply_buf, reply_cap, "@avatar.motion.select error unavailable");
            prov_unlock();
            return true;
        }
        copy_cstr_bounded(s_fb_avatar_pack, sizeof(s_fb_avatar_pack), pack);
        if (ops && ops->nvs_set_str) {
            ops->nvs_set_str(BOTBOD_NVS_KEY_AVATAR, pack);
        }
        snprintf(reply_buf, reply_cap, "@avatar.motion.select ok %s", pack);
        prov_unlock();
        return true;
    }

    if (strncmp(cmd, "avatar.motion.approval=", 23) == 0) {
        bool active = false;
        if (!parse_strict_bool(cmd + 23, &active)) {
            snprintf(reply_buf, reply_cap, "@avatar.motion.approval error invalid");
            prov_unlock();
            return true;
        }
        s_fb_approval_preview = active;
        if (ops && ops->on_avatar_approval_set) {
            ops->on_avatar_approval_set(active);
        }
        snprintf(reply_buf, reply_cap, "@avatar.motion.approval ok %d", active ? 1 : 0);
        prov_unlock();
        return true;
    }

    if (strcmp(cmd, "reset") == 0) {
        if (ops && ops->clear_pairing) {
            ops->clear_pairing();
        }
        if (ops && ops->nvs_erase_key) {
            ops->nvs_erase_key(BOTBOD_NVS_KEY_SDK_TOKEN);
            ops->nvs_erase_key(BOTBOD_NVS_KEY_DEVICE_ID);
        }
        wipe_mem(s_pending_ssid, sizeof(s_pending_ssid));
        wipe_mem(s_pending_pass, sizeof(s_pending_pass));
        s_auth_stopped = false;
        s_backoff_idx = 0;
        prov_unlock();
        snprintf(reply_buf, reply_cap, "@reset ok");
        return true;
    }

    if (strcmp(cmd, "reboot") == 0) {
        prov_unlock();
        snprintf(reply_buf, reply_cap, "@reboot ok");
        if (ops && ops->request_restart) {
            ops->request_restart();
        }
        return true;
    }

    prov_unlock();
    return false;
}

botbod_activate_result_t botbod_activate_step(uint32_t *out_backoff_ms) {
    if (out_backoff_ms) {
        *out_backoff_ms = 0u;
    }
    prov_lock();
    const botbod_prov_ops_t *ops = s_ops;
    if (!ops || !ops->nvs_get_str || !ops->mint_device_token) {
        prov_unlock();
        return BOTBOD_ACT_IDLE;
    }
    if (ops->is_provisioned && ops->is_provisioned()) {
        prov_unlock();
        return BOTBOD_ACT_IDLE;
    }
    if (s_auth_stopped) {
        prov_unlock();
        return BOTBOD_ACT_AUTH_STOPPED;
    }

    char hub_url[BOTBOD_HUB_URL_MAX] = "";
    char sdk_tok[BOTBOD_TOKEN_MAX] = "";
    bool has_hub = ops->nvs_get_str(BOTBOD_NVS_KEY_HUB_URL, hub_url, sizeof(hub_url)) &&
                   hub_url[0] != '\0';
    bool hub_is_auto = has_hub && (strcmp(hub_url, "auto") == 0 || strcmp(hub_url, "AUTO") == 0);
    if (!ops->nvs_get_str(BOTBOD_NVS_KEY_SDK_TOKEN, sdk_tok, sizeof(sdk_tok)) ||
        !botbod_validate_bbsdk_token(sdk_tok)) {
        wipe_mem(sdk_tok, sizeof(sdk_tok));
        prov_unlock();
        return BOTBOD_ACT_IDLE;
    }
    /* 若既未保存明确中枢地址，也未注册 mDNS 自动发现能力，则保持空闲等待配网 */
    if (!has_hub && !ops->discover_hub_mdns) {
        wipe_mem(sdk_tok, sizeof(sdk_tok));
        prov_unlock();
        return BOTBOD_ACT_IDLE;
    }

    if (ops->wifi_is_connected && !ops->wifi_is_connected()) {
        wipe_mem(sdk_tok, sizeof(sdk_tok));
        prov_unlock();
        return BOTBOD_ACT_WAIT_WIFI;
    }

    bool need_discovery = (!has_hub || hub_is_auto);
    bool (*discover_fn)(char *, size_t) = ops->discover_hub_mdns;

    char nid[BOTBOD_NODE_ID_MAX + 1] = "";
    if (!ops->nvs_get_str(BOTBOD_NVS_KEY_DEVICE_ID, nid, sizeof(nid)) ||
        !botbod_validate_device_id(nid)) {
        const char *fallback_nid = ops->node_id ? ops->node_id() : "botbod-device";
        copy_cstr_bounded(nid, sizeof(nid), fallback_nid ? fallback_nid : "botbod-device");
    }
    prov_unlock();

    if (need_discovery) {
        char discovered[BOTBOD_HUB_URL_MAX] = "";
        char norm_url[BOTBOD_HUB_URL_MAX] = "";
        char norm_host[BOTBOD_HOST_MAX + 1] = "";
        if (discover_fn && discover_fn(discovered, sizeof(discovered)) &&
            botbod_normalize_hub_url(discovered, norm_url, sizeof(norm_url),
                                     norm_host, sizeof(norm_host))) {
            copy_cstr_bounded(hub_url, sizeof(hub_url), norm_url);
        } else if (!botbod_mdns_format_fallback_url(BOTBOD_MDNS_DEFAULT_HOST,
                                                    BOTBOD_MDNS_DEFAULT_PORT,
                                                    hub_url, sizeof(hub_url))) {
            wipe_mem(sdk_tok, sizeof(sdk_tok));
            return BOTBOD_ACT_IDLE;
        }
    }

    char access_tok[256] = "";
    char refresh_tok[256] = "";
    int64_t expires_in = 3600;
    int status = ops->mint_device_token(
        hub_url, sdk_tok, nid,
        access_tok, sizeof(access_tok),
        refresh_tok, sizeof(refresh_tok),
        &expires_in);
    wipe_mem(sdk_tok, sizeof(sdk_tok));

    prov_lock();
    if (status == 200 && access_tok[0] != '\0' && refresh_tok[0] != '\0') {
        if (need_discovery && ops->nvs_set_str) {
            /* 自动发现并激活成功后将解析到的可达地址写入 NVS 供后续 WS 建连复用 */
            ops->nvs_set_str(BOTBOD_NVS_KEY_HUB_URL, hub_url);
        }
        bool saved = true;
        if (ops->set_token_pair) {
            saved = ops->set_token_pair(access_tok, refresh_tok, expires_in);
        }
        wipe_mem(access_tok, sizeof(access_tok));
        wipe_mem(refresh_tok, sizeof(refresh_tok));
        if (saved) {
            s_backoff_idx = 0;
            prov_unlock();
            return BOTBOD_ACT_MINT_OK;
        }
        /* NVS 写入失败时回落指数退避，严禁 200ms 紧循环反复请求 /device_token/mint */
        status = -1;
    } else {
        wipe_mem(access_tok, sizeof(access_tok));
        wipe_mem(refresh_tok, sizeof(refresh_tok));
    }

    if (status == 401 || status == 403) {
        s_auth_stopped = true;
        prov_unlock();
        return BOTBOD_ACT_AUTH_STOPPED;
    }

    size_t n_steps = sizeof(k_backoff_ms) / sizeof(k_backoff_ms[0]);
    uint32_t wait_ms = k_backoff_ms[s_backoff_idx < n_steps ? s_backoff_idx : n_steps - 1];
    if (s_backoff_idx + 1u < n_steps) {
        s_backoff_idx++;
    }
    if (out_backoff_ms) {
        *out_backoff_ms = wait_ms;
    }
    prov_unlock();
    return BOTBOD_ACT_RETRY_BACKOFF;
}

bool botbod_portal_apply_form_lang(const botbod_portal_form_t *form, bool is_en,
                                   char *err_buf, size_t err_cap) {
    if (!form || form->ssid[0] == '\0') {
        if (err_buf && err_cap > 0u) {
            snprintf(err_buf, err_cap, "%s",
                     is_en ? "Wi-Fi SSID is required" : "配网表单缺少 Wi-Fi 名称");
        }
        return false;
    }
    prov_lock();
    const botbod_prov_ops_t *ops = s_ops;
    if (!ops || !ops->nvs_set_str) {
        prov_unlock();
        if (err_buf && err_cap > 0u) {
            snprintf(err_buf, err_cap, "%s",
                     is_en ? "Device storage is not ready" : "设备存储未就绪");
        }
        return false;
    }

    if (!ops->nvs_set_str(BOTBOD_NVS_KEY_WIFI_SSID, form->ssid) ||
        !ops->nvs_set_str(BOTBOD_NVS_KEY_WIFI_PASS, form->password)) {
        prov_unlock();
        if (err_buf && err_cap > 0u) {
            snprintf(err_buf, err_cap, "%s",
                     is_en ? "Failed to save Wi-Fi settings" : "保存 Wi-Fi 配置失败");
        }
        return false;
    }

    const char *hub_to_save = form->hub_auto ? "auto" : form->hub_url;
    if (hub_to_save[0] != '\0' && !ops->nvs_set_str(BOTBOD_NVS_KEY_HUB_URL, hub_to_save)) {
        prov_unlock();
        if (err_buf && err_cap > 0u) {
            snprintf(err_buf, err_cap, "%s",
                     is_en ? "Failed to save Hub URL" : "保存中枢地址失败");
        }
        return false;
    }

    if (form->sdk_token[0] != '\0') {
        if (!botbod_validate_bbsdk_token(form->sdk_token) ||
            !ops->nvs_set_str(BOTBOD_NVS_KEY_SDK_TOKEN, form->sdk_token)) {
            prov_unlock();
            if (err_buf && err_cap > 0u) {
                snprintf(err_buf, err_cap, "%s",
                         is_en ? "Failed to save provisioning token" : "保存配网令牌失败");
            }
            return false;
        }
    }

    if (form->device_id[0] != '\0') {
        if (!botbod_validate_device_id(form->device_id) ||
            !ops->nvs_set_str(BOTBOD_NVS_KEY_DEVICE_ID, form->device_id)) {
            prov_unlock();
            if (err_buf && err_cap > 0u) {
                snprintf(err_buf, err_cap, "%s",
                         is_en ? "Failed to save device ID" : "保存设备编号失败");
            }
            return false;
        }
        if (ops->on_device_id_set) {
            ops->on_device_id_set(form->device_id);
        }
    }

    if (ops->is_provisioned && ops->is_provisioned() && ops->clear_pairing) {
        ops->clear_pairing();
    }
    copy_cstr_bounded(s_pending_ssid, sizeof(s_pending_ssid), form->ssid);
    copy_cstr_bounded(s_pending_pass, sizeof(s_pending_pass), form->password);
    s_auth_stopped = false;
    s_backoff_idx = 0;

    char ssid_copy[BOTBOD_SSID_MAX + 1];
    char pass_copy[BOTBOD_PASS_MAX + 1];
    copy_cstr_bounded(ssid_copy, sizeof(ssid_copy), form->ssid);
    copy_cstr_bounded(pass_copy, sizeof(pass_copy), form->password);
    void (*wake_fn)(void) = ops->wake_device;
    void (*wifi_fn)(const char *, const char *) = ops->apply_wifi;
    void (*kick_fn)(void) = ops->kick_activate;
    prov_unlock();

    if (wake_fn) {
        wake_fn();
    }
    if (wifi_fn) {
        wifi_fn(ssid_copy, pass_copy);
    }
    wipe_mem(pass_copy, sizeof(pass_copy));
    if (kick_fn) {
        kick_fn();
    }
    return true;
}

bool botbod_portal_apply_form(const botbod_portal_form_t *form,
                              char *err_buf, size_t err_cap) {
    return botbod_portal_apply_form_lang(form, false, err_buf, err_cap);
}

/* ---------------- 令牌 HTTP 状态码解析与 WSS 断连/刷新退避纯 C 策略 ---------------- */
static const uint32_t k_ws_backoff_ms[] = {2000u, 4000u, 8000u, 15000u, 30000u, 60000u};
static const uint32_t k_refresh_backoff_ms[] = {15000u, 30000u, 60000u, 120000u, 300000u};

static uint64_t sat_add_u64(uint64_t base, uint64_t delta) {
    return (delta > UINT64_MAX - base) ? UINT64_MAX : (base + delta);
}

static uint64_t clamp_token_ttl_s(int64_t expires_in_s) {
    const int64_t k_max_ttl_s = 86400LL * 365LL;
    if (expires_in_s < 120LL) {
        return 3600ULL;
    }
    if (expires_in_s > k_max_ttl_s) {
        return (uint64_t)k_max_ttl_s;
    }
    return (uint64_t)expires_in_s;
}

static void pick_earlier_wait(uint64_t target_ms, uint64_t now_ms, uint32_t *io_wait) {
    uint32_t rem = 50u;
    if (target_ms > now_ms) {
        uint64_t diff = target_ms - now_ms;
        rem = (diff > (uint64_t)UINT32_MAX) ? UINT32_MAX : (uint32_t)diff;
        if (rem < 50u) {
            rem = 50u;
        }
    }
    if (rem < *io_wait) {
        *io_wait = rem;
    }
}

int botbod_http_resolve_status(bool perform_ok, bool headers_complete, int raw_status) {
    if (raw_status < 100 || raw_status > 599) {
        return -1;
    }
    if (perform_ok) {
        return raw_status;
    }
    /* ESP-IDF 对无 WWW-Authenticate 或 Bearer 挑战头的 401 会返回 ESP_ERR_NOT_SUPPORTED，
     * 禁用内置认证重试时会返回 ESP_FAIL；只要响应头已完整接收，3xx/4xx/5xx 须保留真实状态码。
     * 1xx/2xx 若 perform 失败表示正文未收全或协议中断，必须返回 -1 严防截断 JSON 误签。 */
    if (headers_complete && raw_status >= 300) {
        return raw_status;
    }
    return -1;
}

void botbod_net_retry_init(botbod_net_retry_t *st) {
    if (!st) {
        return;
    }
    memset(st, 0, sizeof(*st));
}

void botbod_net_retry_on_token_pair(botbod_net_retry_t *st, uint64_t now_ms, int64_t expires_in_s) {
    if (!st) {
        return;
    }
    memset(st, 0, sizeof(*st));
    uint64_t ttl_s = clamp_token_ttl_s(expires_in_s);
    st->token_expires_ms = sat_add_u64(now_ms, ttl_s * 1000ULL);
}

void botbod_net_retry_on_pairing_cleared(botbod_net_retry_t *st, bool keep_auth_stopped) {
    if (!st) {
        return;
    }
    memset(st, 0, sizeof(*st));
    st->auth_stopped = keep_auth_stopped;
}

void botbod_net_retry_on_wifi_got_ip(botbod_net_retry_t *st) {
    if (!st || st->auth_stopped) {
        /* 已被云端明确 401/403 拒绝的凭据不因 Wi-Fi 闪断恢复而重新发起重连风暴 */
        return;
    }
    st->ws_backoff_idx = 0u;
    st->ws_next_ms = 0ULL;
    st->refresh_backoff_idx = 0u;
    st->refresh_next_ms = 0ULL;
}

void botbod_net_retry_on_ws_connected(botbod_net_retry_t *st) {
    if (!st) {
        return;
    }
    /* 不在此处清零 ws_backoff_idx，防止刚连上即被秒踢时退化为 2 秒紧循环；
     * 仅当在线持续达到稳定阈值后在 on_ws_closed 中重置退避档位。 */
    st->auth_stopped = false;
    st->refresh_needed = false;
    st->refresh_auth_rejected = false;
    st->refresh_backoff_idx = 0u;
    st->refresh_next_ms = 0ULL;
    st->ws_next_ms = 0ULL;
}

void botbod_net_retry_on_ws_closed(botbod_net_retry_t *st,
                                   uint64_t now_ms,
                                   int http_status,
                                   bool stable_session,
                                   bool is_handshake_err,
                                   int consec_errors) {
    if (!st) {
        return;
    }
    if (st->auth_stopped) {
        return;
    }
    bool is_auth_reject = (http_status == 401 || http_status == 403);
    if (!is_auth_reject && stable_session) {
        st->ws_backoff_idx = 0u;
    }
    size_t n_ws = sizeof(k_ws_backoff_ms) / sizeof(k_ws_backoff_ms[0]);
    uint32_t delay_ms = k_ws_backoff_ms[st->ws_backoff_idx < n_ws ? st->ws_backoff_idx : (n_ws - 1u)];
    if ((size_t)st->ws_backoff_idx + 1u < n_ws) {
        st->ws_backoff_idx++;
    }
    uint64_t next_ws = sat_add_u64(now_ms, delay_ms);
    if (!(st->refresh_needed && st->refresh_auth_rejected && st->ws_next_ms > next_ws)) {
        st->ws_next_ms = next_ws;
    }

    if (is_auth_reject) {
        /* 仅标记需要刷新且严守已有 refresh_next_ms 冷却，绝不穿透冷却引发高频刷新风暴 */
        st->refresh_needed = true;
        st->refresh_auth_rejected = true;
    } else if (is_handshake_err && consec_errors >= 2) {
        st->refresh_needed = true;
    }
}

bool botbod_net_retry_should_refresh(const botbod_net_retry_t *st,
                                     uint64_t now_ms,
                                     bool *out_forced,
                                     bool *out_auth_rejected) {
    if (out_forced) {
        *out_forced = false;
    }
    if (out_auth_rejected) {
        *out_auth_rejected = false;
    }
    if (!st || st->auth_stopped) {
        return false;
    }
    if (now_ms < st->refresh_next_ms) {
        return false;
    }
    if (st->refresh_needed) {
        if (out_forced) {
            *out_forced = true;
        }
        if (out_auth_rejected) {
            *out_auth_rejected = st->refresh_auth_rejected;
        }
        return true;
    }
    if (st->token_expires_ms > 0ULL) {
        uint64_t due = (st->token_expires_ms > 120000ULL) ? (st->token_expires_ms - 120000ULL) : 0ULL;
        if (now_ms >= due) {
            return true;
        }
    }
    return false;
}

botbod_refresh_action_t botbod_net_retry_on_refresh_result(botbod_net_retry_t *st,
                                                           uint64_t now_ms,
                                                           int http_status,
                                                           bool has_valid_pair,
                                                           int64_t expires_in_s,
                                                           bool missing_refresh_token,
                                                           bool was_auth_rejected) {
    if (!st) {
        return BOTBOD_REFRESH_ACT_NONE;
    }
    st->refresh_needed = false;
    st->refresh_auth_rejected = false;

    if (missing_refresh_token) {
        if (was_auth_rejected) {
            st->auth_stopped = true;
            return BOTBOD_REFRESH_ACT_CLEAR_AUTH;
        }
        st->refresh_next_ms = sat_add_u64(now_ms, 300000ULL);
        return BOTBOD_REFRESH_ACT_RETRY_BACKOFF;
    }
    if (http_status == 200 && has_valid_pair) {
        botbod_net_retry_on_token_pair(st, now_ms, expires_in_s);
        return BOTBOD_REFRESH_ACT_UPDATED;
    }
    if (http_status == 401 || http_status == 403) {
        st->auth_stopped = true;
        return BOTBOD_REFRESH_ACT_CLEAR_AUTH;
    }

    size_t n_ref = sizeof(k_refresh_backoff_ms) / sizeof(k_refresh_backoff_ms[0]);
    uint32_t delay_ms = k_refresh_backoff_ms[st->refresh_backoff_idx < n_ref ? st->refresh_backoff_idx : (n_ref - 1u)];
    if ((size_t)st->refresh_backoff_idx + 1u < n_ref) {
        st->refresh_backoff_idx++;
    }
    st->refresh_next_ms = sat_add_u64(now_ms, delay_ms);
    if (was_auth_rejected) {
        /* 已知访问令牌被 401/403 拒绝：冷却期间禁止拿旧令牌再撞 WSS，待冷却结束优先重试刷新 */
        st->refresh_needed = true;
        st->refresh_auth_rejected = true;
        st->ws_next_ms = st->refresh_next_ms;
    }
    return BOTBOD_REFRESH_ACT_RETRY_BACKOFF;
}

bool botbod_net_retry_can_connect_ws(const botbod_net_retry_t *st, uint64_t now_ms) {
    if (!st || st->auth_stopped) {
        return false;
    }
    if (st->refresh_needed && st->refresh_auth_rejected) {
        return false;
    }
    return now_ms >= st->ws_next_ms;
}

uint32_t botbod_net_retry_next_wait_ms(const botbod_net_retry_t *st,
                                       uint64_t now_ms,
                                       bool wifi_connected,
                                       bool provisioned,
                                       bool ws_running,
                                       uint32_t activate_backoff_ms,
                                       bool softap_active) {
    uint32_t idle_cap = softap_active ? 3000u : 30000u;
    if (!provisioned) {
        if (activate_backoff_ms > 0u) {
            uint32_t w = activate_backoff_ms < 50u ? 50u : activate_backoff_ms;
            if (softap_active && w > 3000u) {
                return 3000u;
            }
            return w > 60000u ? 60000u : w;
        }
        return idle_cap;
    }
    uint32_t wait = idle_cap;
    if (!wifi_connected || !st || st->auth_stopped) {
        return wait;
    }
    if (!ws_running) {
        if (st->refresh_needed && st->refresh_auth_rejected) {
            pick_earlier_wait(st->refresh_next_ms, now_ms, &wait);
        } else {
            pick_earlier_wait(st->ws_next_ms, now_ms, &wait);
        }
    }
    if (st->refresh_needed) {
        pick_earlier_wait(st->refresh_next_ms, now_ms, &wait);
    } else if (st->token_expires_ms > 0ULL) {
        uint64_t due = (st->token_expires_ms > 120000ULL) ? (st->token_expires_ms - 120000ULL) : 0ULL;
        if (st->refresh_next_ms > due) {
            due = st->refresh_next_ms;
        }
        pick_earlier_wait(due, now_ms, &wait);
    }
    return wait;
}
