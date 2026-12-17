/*
 * Copyright (c) BotBod Contributors
 * BotBod 466x466 圆屏安全区几何、多智能体状态与物理审批队列状态机（线程安全）
 * SPDX-License-Identifier: Apache-2.0
 */

#include "botbod_core.h"

#include <math.h>
#include <stdio.h>
#include <string.h>

#ifdef ESP_PLATFORM
#include "esp_heap_caps.h"
#include "freertos/FreeRTOS.h"
#include "freertos/semphr.h"
#else
#include <pthread.h>
#endif

typedef struct {
    const char *id;
    const char *display_name_zh;
    const char *display_name_en;
} botbod_bot_default_t;

/* 离线冷启动兜底智能体清单（中英双语一致，联网后由中枢 bot.list 实时替换） */
static const botbod_bot_default_t k_default_bots[] = {
    {"grok-bot", "xAI Grok Bot", "xAI Grok Bot"},
    {"openai-dots", "OpenAI Dots", "OpenAI Dots"},
    {"bytedance-xiaodou", "字节小豆", "Byte Xiaodou"},
    {"coze", "字节扣子", "Byte Coze"},
    {"local-companion", "本地伴侣", "Local Companion"},
};

#ifdef ESP_PLATFORM
/* 卸载 ~11.4 KB 列表与审批队列至八线 PSRAM，留出充沛内部 DMA 堆余量（>75 KB） */
static botbod_ui_bot_entry_t *s_bots = NULL;
static botbod_ui_approval_item_t *s_queue = NULL;
#else
static botbod_ui_bot_entry_t s_bots[BOTBOD_MAX_BOTS];
static botbod_ui_approval_item_t s_queue[BOTBOD_APPROVAL_QUEUE_CAP];
#endif
static size_t s_bot_count = 0;
static uint32_t s_bots_rev = 0;
static char s_active_bot_id[BOTBOD_BOT_ID_MAX + 1] = "grok-bot";
static char s_active_bot_display[BOTBOD_DISPLAY_NAME_MAX + 1] = "xAI Grok Bot";
static bool s_active_bot_realtime_voice = false;
static size_t s_active_idx = 0;

static size_t s_q_count = 0;
static uint32_t s_next_card_version = 1u;
static uint32_t s_presented_card_version = 0u;
static char s_presented_approval_id[BOTBOD_UUID_LEN + 1] = "";
static bool s_swallowed_aux = false;
static bool s_swallowed_talk = false;
static char s_toast_text[BOTBOD_DISPLAY_NAME_MAX + 32] = "";
static uint32_t s_toast_seq = 0;
static bool s_lang_en = false;

#ifdef ESP_PLATFORM
static void ensure_ui_storage_ready(void) {
    if (!s_bots) {
        s_bots = heap_caps_calloc(BOTBOD_MAX_BOTS, sizeof(botbod_ui_bot_entry_t),
                                  MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
        if (!s_bots) {
            s_bots = calloc(BOTBOD_MAX_BOTS, sizeof(botbod_ui_bot_entry_t));
        }
    }
    if (!s_queue) {
        s_queue = heap_caps_calloc(BOTBOD_APPROVAL_QUEUE_CAP, sizeof(botbod_ui_approval_item_t),
                                   MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
        if (!s_queue) {
            s_queue = calloc(BOTBOD_APPROVAL_QUEUE_CAP, sizeof(botbod_ui_approval_item_t));
        }
    }
}

static StaticSemaphore_t s_ui_mutex_buf;
static SemaphoreHandle_t s_ui_mutex = NULL;

void botbod_ui_early_init(void) {
    if (!s_ui_mutex) {
        s_ui_mutex = xSemaphoreCreateMutexStatic(&s_ui_mutex_buf);
    }
    ensure_ui_storage_ready();
}

static void ui_lock(void) {
    if (!s_ui_mutex) {
        botbod_ui_early_init();
    }
    if (s_ui_mutex) {
        xSemaphoreTake(s_ui_mutex, portMAX_DELAY);
    }
    ensure_ui_storage_ready();
}

static void ui_unlock(void) {
    if (s_ui_mutex) {
        xSemaphoreGive(s_ui_mutex);
    }
}
#else
static pthread_mutex_t s_ui_mutex = PTHREAD_MUTEX_INITIALIZER;

void botbod_ui_early_init(void) {}

static void ui_lock(void) {
    pthread_mutex_lock(&s_ui_mutex);
}

static void ui_unlock(void) {
    pthread_mutex_unlock(&s_ui_mutex);
}
#endif

static size_t utf8_valid_seq_len(const unsigned char *p, size_t avail) {
    if (!p || avail == 0u || p[0] == 0u) {
        return 0u;
    }
    unsigned char b0 = p[0];
    if (b0 < 0x80u) {
        return 1u;
    }
    if (b0 >= 0xC2u && b0 <= 0xDFu) {
        if (avail >= 2u && (p[1] & 0xC0u) == 0x80u) {
            return 2u;
        }
        return 0u;
    }
    if (b0 >= 0xE0u && b0 <= 0xEFu) {
        if (avail >= 3u && (p[1] & 0xC0u) == 0x80u && (p[2] & 0xC0u) == 0x80u) {
            if (b0 == 0xE0u && p[1] < 0xA0u) return 0u; /* 禁止过长编码 */
            if (b0 == 0xEDu && p[1] >= 0xA0u) return 0u; /* 禁止 UTF-16 代理项 */
            return 3u;
        }
        return 0u;
    }
    if (b0 >= 0xF0u && b0 <= 0xF4u) {
        if (avail >= 4u && (p[1] & 0xC0u) == 0x80u && (p[2] & 0xC0u) == 0x80u &&
            (p[3] & 0xC0u) == 0x80u) {
            if (b0 == 0xF0u && p[1] < 0x90u) return 0u; /* 禁止过长编码 */
            if (b0 == 0xF4u && p[1] >= 0x90u) return 0u; /* 超出 U+10FFFF */
            return 4u;
        }
        return 0u;
    }
    return 0u;
}

size_t botbod_utf8_copy(char *dst, size_t cap, const char *src) {
    if (!dst || cap == 0u) {
        return 0u;
    }
    if (!src) {
        dst[0] = '\0';
        return 0u;
    }
    size_t max_len = cap - 1u;
    size_t out = 0u;
    const unsigned char *p = (const unsigned char *)src;
    while (*p != 0u) {
        size_t rem = 0u;
        while (rem < 4u && p[rem] != 0u) {
            rem++;
        }
        size_t seq = utf8_valid_seq_len(p, rem);
        if (seq == 0u) {
            /* 跳过上游混入的非法残缺字节，防止乱码流进入界面或协议字段 */
            p++;
            continue;
        }
        if (out + seq > max_len) {
            /* 严守 UTF-8 完整码点边界，绝不在多字节汉字中间劈断 */
            break;
        }
        memcpy(dst + out, p, seq);
        out += seq;
        p += seq;
    }
    dst[out] = '\0';
    return out;
}

size_t botbod_utf8_trim_tail_inplace(char *buf, size_t max_bytes) {
    if (!buf || max_bytes == 0u) {
        return 0u;
    }
    size_t limit = max_bytes - 1u;
    const char *nul = (const char *)memchr(buf, '\0', limit);
    size_t len = nul ? (size_t)(nul - buf) : limit;
    buf[len] = '\0';
    if (len == 0u) {
        return 0u;
    }
    /* 从末尾向前回溯最多 4 字节，清除被 snprintf 截成半个多字节汉字的残缺尾字节 */
    size_t pos = len;
    while (pos > 0u && (((unsigned char)buf[pos - 1u] & 0xC0u) == 0x80u)) {
        pos--;
    }
    if (pos == 0u) {
        buf[0] = '\0';
        return 0u;
    }
    size_t lead = pos - 1u;
    size_t tail_avail = len - lead;
    size_t valid = utf8_valid_seq_len((const unsigned char *)buf + lead, tail_avail);
    if (valid == 0u) {
        buf[lead] = '\0';
        return lead;
    }
    if (lead + valid < len) {
        buf[lead + valid] = '\0';
        return lead + valid;
    }
    return len;
}

static void copy_cstr(char *dst, size_t cap, const char *src) {
    (void)botbod_utf8_copy(dst, cap, src);
}

static void load_default_bots_locked(void) {
#ifdef ESP_PLATFORM
    if (!s_bots) {
        return;
    }
#endif
    size_t n = sizeof(k_default_bots) / sizeof(k_default_bots[0]);
    if (n > BOTBOD_MAX_BOTS) {
        n = BOTBOD_MAX_BOTS;
    }
    memset(s_bots, 0, sizeof(botbod_ui_bot_entry_t) * BOTBOD_MAX_BOTS);
    for (size_t i = 0; i < n; ++i) {
        copy_cstr(s_bots[i].id, sizeof(s_bots[i].id), k_default_bots[i].id);
        copy_cstr(s_bots[i].display_name, sizeof(s_bots[i].display_name),
                  s_lang_en ? k_default_bots[i].display_name_en : k_default_bots[i].display_name_zh);
        s_bots[i].realtime_voice = false;
    }
    s_bot_count = n;
}

static void relocalize_default_bots_locked(void) {
#ifdef ESP_PLATFORM
    if (!s_bots) {
        return;
    }
#endif
    if (s_bots_rev != 0u) {
        return;
    }
    size_t def_n = sizeof(k_default_bots) / sizeof(k_default_bots[0]);
    for (size_t i = 0; i < s_bot_count; ++i) {
        for (size_t j = 0; j < def_n; ++j) {
            if (strcmp(s_bots[i].id, k_default_bots[j].id) == 0) {
                const char *dn = s_lang_en ? k_default_bots[j].display_name_en
                                           : k_default_bots[j].display_name_zh;
                copy_cstr(s_bots[i].display_name, sizeof(s_bots[i].display_name), dn);
                if (strcmp(s_active_bot_id, s_bots[i].id) == 0) {
                    copy_cstr(s_active_bot_display, sizeof(s_active_bot_display), dn);
                }
                break;
            }
        }
    }
}

static void ensure_bots_ready_locked(void) {
    if (s_bot_count == 0) {
        load_default_bots_locked();
    }
}

void botbod_ui_core_reset(void) {
    ui_lock();
    load_default_bots_locked();
    s_bots_rev = 0;
    if (s_bot_count > 0) {
        copy_cstr(s_active_bot_id, sizeof(s_active_bot_id), s_bots[0].id);
        copy_cstr(s_active_bot_display, sizeof(s_active_bot_display), s_bots[0].display_name);
        s_active_bot_realtime_voice = s_bots[0].realtime_voice;
    } else {
        s_active_bot_realtime_voice = false;
    }
    s_active_idx = 0;
#ifdef ESP_PLATFORM
    if (s_queue)
#endif
    {
        memset(s_queue, 0, sizeof(botbod_ui_approval_item_t) * BOTBOD_APPROVAL_QUEUE_CAP);
    }
    s_q_count = 0;
    s_next_card_version = 1u;
    s_presented_card_version = 0u;
    s_presented_approval_id[0] = '\0';
    s_swallowed_aux = false;
    s_swallowed_talk = false;
    s_toast_text[0] = '\0';
    s_toast_seq = 0;
    s_lang_en = false;
    ui_unlock();
}

void botbod_ui_set_lang_en(bool is_en) {
    ui_lock();
    bool changed = (s_lang_en != is_en);
    s_lang_en = is_en;
    if (changed) {
        relocalize_default_bots_locked();
    }
    ui_unlock();
}

bool botbod_ui_is_lang_en(void) {
    ui_lock();
    bool en = s_lang_en;
    ui_unlock();
    return en;
}

void botbod_ui_compute_round_layout(uint16_t width, uint16_t height,
                                    botbod_round_layout_t *out) {
    if (!out) {
        return;
    }
    uint16_t min_edge = width < height ? width : height;
    uint16_t margin = min_edge >= 240u ? 20u : 8u;
    uint16_t safe_diam = (min_edge > margin) ? (uint16_t)(min_edge - margin) : min_edge;
    uint16_t sq = (uint16_t)((double)safe_diam / 1.4142135623730951);
    out->screen_w = width;
    out->screen_h = height;
    out->safe_circle_diam = safe_diam;
    out->safe_square_edge = sq;
    out->safe_square_x = (uint16_t)((width - sq) / 2u);
    out->safe_square_y = (uint16_t)((height - sq) / 2u);
}

size_t botbod_ui_get_bot_count(void) {
    ui_lock();
    ensure_bots_ready_locked();
    size_t n = s_bot_count;
    ui_unlock();
    return n;
}

bool botbod_ui_get_bot_at(size_t index, char *out_id, size_t id_cap,
                          char *out_name, size_t name_cap) {
    ui_lock();
    ensure_bots_ready_locked();
    if (index >= s_bot_count) {
        ui_unlock();
        return false;
    }
    if (out_id && id_cap > 0) {
        copy_cstr(out_id, id_cap, s_bots[index].id);
    }
    if (out_name && name_cap > 0) {
        copy_cstr(out_name, name_cap, s_bots[index].display_name);
    }
    ui_unlock();
    return true;
}

bool botbod_ui_get_active_bot(char *out_id, size_t id_cap,
                              char *out_name, size_t name_cap) {
    ui_lock();
    ensure_bots_ready_locked();
    if (out_id && id_cap > 0) {
        copy_cstr(out_id, id_cap, s_active_bot_id);
    }
    if (out_name && name_cap > 0) {
        copy_cstr(out_name, name_cap, s_active_bot_display);
    }
    bool ok = (s_active_bot_id[0] != '\0');
    ui_unlock();
    return ok;
}

bool botbod_ui_active_bot_supports_realtime_voice(void) {
    ui_lock();
    ensure_bots_ready_locked();
    bool ok = s_active_bot_realtime_voice;
    ui_unlock();
    return ok;
}

bool botbod_ui_get_bot_realtime_voice(const char *bot_id) {
    if (!bot_id || !bot_id[0]) {
        return false;
    }
    ui_lock();
    ensure_bots_ready_locked();
    bool ok = false;
    for (size_t i = 0; i < s_bot_count; ++i) {
        if (strcmp(s_bots[i].id, bot_id) == 0) {
            ok = s_bots[i].realtime_voice;
            break;
        }
    }
    ui_unlock();
    return ok;
}

bool botbod_ui_has_approval(void) {
    ui_lock();
    bool has = (s_q_count > 0);
    ui_unlock();
    return has;
}

bool botbod_ui_update_bots(const botbod_ui_bot_entry_t *bots, size_t count,
                           const char *active_bot_id) {
    if (!bots || count == 0) {
        return false;
    }
    ui_lock();
    size_t written = 0;
    for (size_t i = 0; i < count && written < BOTBOD_MAX_BOTS; ++i) {
        if (!bots[i].id[0]) {
            continue;
        }
        copy_cstr(s_bots[written].id, sizeof(s_bots[written].id), bots[i].id);
        const char *dn = bots[i].display_name[0] ? bots[i].display_name : bots[i].id;
        copy_cstr(s_bots[written].display_name, sizeof(s_bots[written].display_name), dn);
        s_bots[written].realtime_voice = bots[i].realtime_voice;
        written++;
    }
    if (written == 0) {
        ui_unlock();
        return false;
    }
    s_bot_count = written;
    s_bots_rev++;

    /* 对齐中枢真实激活智能体（若未指定且旧项已不在列表则回退至首项） */
    const char *want = (active_bot_id && active_bot_id[0]) ? active_bot_id : s_active_bot_id;
    bool matched = false;
    for (size_t i = 0; i < s_bot_count; ++i) {
        if (strcmp(s_bots[i].id, want) == 0) {
            s_active_idx = i;
            copy_cstr(s_active_bot_id, sizeof(s_active_bot_id), s_bots[i].id);
            copy_cstr(s_active_bot_display, sizeof(s_active_bot_display), s_bots[i].display_name);
            s_active_bot_realtime_voice = s_bots[i].realtime_voice;
            matched = true;
            break;
        }
    }
    if (!matched) {
        if (active_bot_id && active_bot_id[0]) {
            s_active_idx = 0;
            copy_cstr(s_active_bot_id, sizeof(s_active_bot_id), active_bot_id);
            copy_cstr(s_active_bot_display, sizeof(s_active_bot_display), active_bot_id);
            s_active_bot_realtime_voice = false;
        } else {
            s_active_idx = 0;
            copy_cstr(s_active_bot_id, sizeof(s_active_bot_id), s_bots[0].id);
            copy_cstr(s_active_bot_display, sizeof(s_active_bot_display), s_bots[0].display_name);
            s_active_bot_realtime_voice = s_bots[0].realtime_voice;
        }
    }
    ui_unlock();
    return true;
}

void botbod_ui_show_toast(const char *text) {
    if (!text || !text[0]) {
        return;
    }
    ui_lock();
    copy_cstr(s_toast_text, sizeof(s_toast_text), text);
    s_toast_seq++;
    ui_unlock();
}

static void set_active_bot_locked(const char *bot_id, const char *display_name) {
    ensure_bots_ready_locked();
    copy_cstr(s_active_bot_id, sizeof(s_active_bot_id), bot_id);
    const char *resolved_name = (display_name && display_name[0]) ? display_name : bot_id;
    bool resolved_rt = false;
    for (size_t i = 0; i < s_bot_count; ++i) {
        if (strcmp(s_bots[i].id, bot_id) == 0) {
            s_active_idx = i;
            resolved_rt = s_bots[i].realtime_voice;
            if (!display_name || !display_name[0]) {
                resolved_name = s_bots[i].display_name;
            }
            break;
        }
    }
    s_active_bot_realtime_voice = resolved_rt;
    copy_cstr(s_active_bot_display, sizeof(s_active_bot_display), resolved_name);
    snprintf(s_toast_text, sizeof(s_toast_text),
             s_lang_en ? "Switched: %s" : "已切换: %s", s_active_bot_display);
    botbod_utf8_trim_tail_inplace(s_toast_text, sizeof(s_toast_text));
    s_toast_seq++;
}

bool botbod_ui_set_active_bot(const char *bot_id, const char *display_name) {
    if (!bot_id || !bot_id[0]) {
        return false;
    }
    ui_lock();
    set_active_bot_locked(bot_id, display_name);
    ui_unlock();
    return true;
}

bool botbod_ui_cycle_next_bot(char *out_bot_id, size_t id_cap) {
    ui_lock();
    ensure_bots_ready_locked();
    if (s_bot_count == 0) {
        ui_unlock();
        return false;
    }
    s_active_idx = (s_active_idx + 1u) % s_bot_count;
    set_active_bot_locked(s_bots[s_active_idx].id, s_bots[s_active_idx].display_name);
    if (out_bot_id && id_cap > 0) {
        copy_cstr(out_bot_id, id_cap, s_active_bot_id);
    }
    ui_unlock();
    return true;
}

static void copy_cstr_bounded(char *dst, size_t cap, const char *src, size_t src_cap) {
    if (!dst || cap == 0u) {
        return;
    }
    if (!src || src_cap == 0u) {
        dst[0] = '\0';
        return;
    }
    /* 若上游传入未封尾的定长字符数组，先按 src_cap 封尾再经 UTF-8 码点清洗拷贝 */
    size_t max_len = cap - 1u;
    size_t out = 0u;
    size_t pos = 0u;
    const unsigned char *p = (const unsigned char *)src;
    while (pos < src_cap && p[pos] != 0u) {
        size_t rem = src_cap - pos;
        if (rem > 4u) rem = 4u;
        size_t avail = 0u;
        while (avail < rem && p[pos + avail] != 0u) {
            avail++;
        }
        size_t seq = utf8_valid_seq_len(p + pos, avail);
        if (seq == 0u) {
            pos++;
            continue;
        }
        if (out + seq > max_len) {
            break;
        }
        memcpy(dst + out, p + pos, seq);
        out += seq;
        pos += seq;
    }
    dst[out] = '\0';
}

bool botbod_ui_enqueue_approval(const botbod_ui_approval_item_t *item) {
    if (!item || !item->approval_id[0]) {
        return false;
    }
    char clean_id[BOTBOD_UUID_LEN + 1];
    copy_cstr_bounded(clean_id, sizeof(clean_id), item->approval_id, sizeof(item->approval_id));
    if (!clean_id[0]) {
        return false;
    }
    ui_lock();
#ifdef ESP_PLATFORM
    if (!s_queue) {
        ui_unlock();
        return false;
    }
#endif
    for (size_t i = 0; i < s_q_count; ++i) {
        if (strcmp(s_queue[i].approval_id, clean_id) == 0) {
            ui_unlock();
            return false;
        }
    }
    if (s_q_count >= BOTBOD_APPROVAL_QUEUE_CAP) {
        ui_unlock();
        return false;
    }
    botbod_ui_approval_item_t *dst = &s_queue[s_q_count];
    memset(dst, 0, sizeof(*dst));
    dst->used = true;
    dst->decided = false;
    dst->timed_out = false;
    dst->submitting = false;
    dst->submitted_option = -1;
    if (s_next_card_version == 0u) {
        s_next_card_version = 1u;
    }
    dst->card_version = s_next_card_version++;
    copy_cstr(dst->approval_id, sizeof(dst->approval_id), clean_id);
    copy_cstr_bounded(dst->interaction_id, sizeof(dst->interaction_id),
                      item->interaction_id, sizeof(item->interaction_id));
    copy_cstr_bounded(dst->nonce_token, sizeof(dst->nonce_token),
                      item->nonce_token, sizeof(item->nonce_token));
    copy_cstr_bounded(dst->bot_id, sizeof(dst->bot_id), item->bot_id, sizeof(item->bot_id));
    copy_cstr_bounded(dst->action, sizeof(dst->action), item->action, sizeof(item->action));
    copy_cstr_bounded(dst->title, sizeof(dst->title), item->title, sizeof(item->title));
    copy_cstr_bounded(dst->summary, sizeof(dst->summary), item->summary, sizeof(item->summary));
    copy_cstr_bounded(dst->risk_level, sizeof(dst->risk_level),
                      item->risk_level, sizeof(item->risk_level));
    dst->ttl_seconds = item->ttl_seconds;
    dst->deadline_ms = item->deadline_ms;

    size_t opt_n = item->option_count;
    if (opt_n > BOTBOD_OPTIONS_MAX) {
        opt_n = BOTBOD_OPTIONS_MAX;
    }
    if (opt_n < 2u) {
        /* 非多选项二元审批仅补充本地圆屏按键提示文案，绝不伪造远端多选项标记 */
        dst->has_remote_options = false;
        dst->option_count = 2u;
        copy_cstr(dst->options[0], BOTBOD_OPTION_BYTES_MAX + 1u,
                  s_lang_en ? "Approve [BOOT]" : "允许执行 [BOOT]");
        copy_cstr(dst->options[1], BOTBOD_OPTION_BYTES_MAX + 1u,
                  s_lang_en ? "Deny [PWR]" : "拒绝执行 [PWR]");
    } else {
        dst->has_remote_options = true;
        dst->option_count = opt_n;
        for (size_t i = 0; i < opt_n; ++i) {
            copy_cstr_bounded(dst->options[i], sizeof(dst->options[i]),
                              item->options[i], sizeof(item->options[i]));
        }
    }
    s_q_count++;
    ui_unlock();
    return true;
}

static void pop_approval_at_locked(size_t pos) {
    if (pos >= s_q_count) {
        return;
    }
    bool popped_head = (pos == 0u);
    for (size_t i = pos + 1u; i < s_q_count; ++i) {
        s_queue[i - 1u] = s_queue[i];
    }
    s_q_count--;
    memset(&s_queue[s_q_count], 0, sizeof(s_queue[s_q_count]));
    if (popped_head && s_q_count == 0u) {
        s_presented_card_version = 0u;
        s_presented_approval_id[0] = '\0';
    }
}

static bool decide_bound_locked(const char *expected_id,
                                uint32_t expected_version,
                                int option_index,
                                uint64_t now_ms,
                                bool defer_pop,
                                botbod_ui_approval_item_t *out_decided) {
    if (s_q_count == 0u || option_index < 0 ||
        (size_t)option_index >= s_queue[0].option_count) {
        return false;
    }
    if (s_queue[0].submitting) {
        /* 卡片已在提交中，禁止重复点击或重复触发 */
        return false;
    }
    if (s_queue[0].deadline_ms > 0u && now_ms > 0u && now_ms >= s_queue[0].deadline_ms) {
        /* 同一把锁内拦截临界超时卡片，禁止在过期瞬间误批 */
        s_queue[0].timed_out = true;
        pop_approval_at_locked(0u);
        return false;
    }
    if (expected_id && expected_id[0] != '\0' &&
        strcmp(s_queue[0].approval_id, expected_id) != 0) {
        return false;
    }
    if (expected_version != 0u && s_queue[0].card_version != expected_version) {
        return false;
    }
    s_queue[0].decided = true;
    s_queue[0].submitted_option = option_index;
    if (defer_pop) {
        s_queue[0].submitting = true;
        if (out_decided) {
            *out_decided = s_queue[0];
        }
        return true;
    }
    if (out_decided) {
        *out_decided = s_queue[0];
    }
    pop_approval_at_locked(0u);
    s_presented_card_version = 0u;
    s_presented_approval_id[0] = '\0';
    return true;
}

static bool decide_current_locked(int option_index,
                                  uint64_t now_ms,
                                  bool defer_pop,
                                  botbod_ui_approval_item_t *out_decided) {
    if (s_q_count == 0u) {
        return false;
    }
    /* 若界面曾展示过旧卡片而队首已因过期/撤回换卡，未重新刷新视图前严禁旧操作落到新卡片 */
    if (s_presented_card_version != 0u &&
        (s_queue[0].card_version != s_presented_card_version ||
         strcmp(s_queue[0].approval_id, s_presented_approval_id) != 0)) {
        return false;
    }
    return decide_bound_locked(
        s_presented_approval_id[0] ? s_presented_approval_id : NULL,
        s_presented_card_version,
        option_index,
        now_ms,
        defer_pop,
        out_decided);
}

bool botbod_ui_decide_current(int option_index,
                              botbod_ui_approval_item_t *out_decided) {
    ui_lock();
    bool ok = decide_current_locked(option_index, 0u, false, out_decided);
    ui_unlock();
    return ok;
}

bool botbod_ui_decide_bound(const char *approval_id, uint32_t card_version,
                            int option_index, uint64_t now_ms,
                            botbod_ui_approval_item_t *out_decided) {
    if (!approval_id || !approval_id[0] || card_version == 0u) {
        return false;
    }
    ui_lock();
    bool ok = decide_bound_locked(approval_id, card_version, option_index,
                                  now_ms, false, out_decided);
    ui_unlock();
    return ok;
}

bool botbod_ui_begin_submit_bound(const char *approval_id, uint32_t card_version,
                                  int option_index, uint64_t now_ms,
                                  botbod_ui_approval_item_t *out_decided) {
    if (!approval_id || !approval_id[0] || card_version == 0u) {
        return false;
    }
    ui_lock();
    bool ok = decide_bound_locked(approval_id, card_version, option_index,
                                  now_ms, true, out_decided);
    ui_unlock();
    return ok;
}

bool botbod_ui_resolve_approval_by_id(const char *approval_id) {
    if (!approval_id || !approval_id[0]) {
        return false;
    }
    ui_lock();
    for (size_t i = 0; i < s_q_count; ++i) {
        if (strcmp(s_queue[i].approval_id, approval_id) == 0) {
            if (i == 0u && s_presented_card_version == s_queue[0].card_version) {
                s_presented_card_version = 0u;
                s_presented_approval_id[0] = '\0';
            }
            pop_approval_at_locked(i);
            ui_unlock();
            return true;
        }
    }
    ui_unlock();
    return false;
}

bool botbod_ui_revoke_approval_by_id(const char *approval_id) {
    return botbod_ui_resolve_approval_by_id(approval_id);
}

bool botbod_ui_revoke_submitting_approval(void) {
    ui_lock();
    if (s_q_count == 0u || !s_queue[0].submitting) {
        ui_unlock();
        return false;
    }
    if (s_presented_card_version == s_queue[0].card_version) {
        s_presented_card_version = 0u;
        s_presented_approval_id[0] = '\0';
    }
    pop_approval_at_locked(0u);
    ui_unlock();
    return true;
}

size_t botbod_ui_expire_timeouts(uint64_t now_ms,
                                 botbod_ui_approval_item_t *out_expired,
                                 size_t max_expired) {
    ui_lock();
    size_t expired_n = 0;
    size_t write_idx = 0;
    for (size_t i = 0; i < s_q_count; ++i) {
        if (s_queue[i].deadline_ms > 0) {
            if (s_queue[i].submitting) {
                /* 已提交等待中枢回执的卡片给予 5 秒宽限期，宽限满后仅本地解卡，禁止补发二次超时拒绝 */
                if (now_ms >= s_queue[i].deadline_ms + 5000ULL) {
                    if (i == 0u && s_presented_card_version == s_queue[0].card_version) {
                        s_presented_card_version = 0u;
                        s_presented_approval_id[0] = '\0';
                    }
                    continue;
                }
            } else if (now_ms >= s_queue[i].deadline_ms) {
                s_queue[i].timed_out = true;
                if (out_expired && expired_n < max_expired) {
                    out_expired[expired_n] = s_queue[i];
                }
                expired_n++;
                continue;
            }
        }
        if (write_idx != i) {
            s_queue[write_idx] = s_queue[i];
        }
        write_idx++;
    }
    for (size_t i = write_idx; i < s_q_count; ++i) {
        memset(&s_queue[i], 0, sizeof(s_queue[i]));
    }
    s_q_count = write_idx;
    ui_unlock();
    return expired_n;
}

uint32_t botbod_ui_filter_buttons_at(uint32_t raw_events, uint64_t now_ms,
                                     bool defer_pop, int *out_button_option,
                                     botbod_ui_approval_item_t *out_decided) {
    if (out_button_option) {
        *out_button_option = -1;
    }
    uint32_t filtered = raw_events;

    ui_lock();
    /* 审批弹窗期间抢占物理按键：
     * - 下方 BOOT 键（AUX）为允许（选项 0），上方 PWR 键（TALK）为拒绝；
     * - 同批双键冲突时故障闭锁默认拒绝（绝不优先允许）；
     * - 校验当前卡片版本、提交中状态与有效期，避免旧卡操作落到新卡。 */
    if (s_q_count > 0) {
        bool has_aux = (raw_events & BOTBOD_BTN_AUX_PRESS) != 0u;
        bool has_talk = (raw_events & BOTBOD_BTN_TALK_PRESS) != 0u;
        if (has_aux || has_talk) {
            int deny_opt = (s_queue[0].has_remote_options && s_queue[0].option_count >= 2u)
                               ? (int)(s_queue[0].option_count - 1u)
                               : 1;
            int chosen = has_talk ? deny_opt : 0;
            if (decide_current_locked(chosen, now_ms, defer_pop, out_decided) &&
                out_button_option) {
                *out_button_option = chosen;
            }
            if (has_aux) {
                s_swallowed_aux = true;
            }
            if (has_talk) {
                s_swallowed_talk = true;
            }
        }
    }

    if (s_swallowed_aux) {
        filtered &= ~(BOTBOD_BTN_AUX_PRESS | BOTBOD_BTN_AUX_RELEASE);
        if (raw_events & BOTBOD_BTN_AUX_RELEASE) {
            s_swallowed_aux = false;
        }
    }
    if (s_swallowed_talk) {
        filtered &= ~(BOTBOD_BTN_TALK_PRESS | BOTBOD_BTN_TALK_RELEASE);
        if (raw_events & BOTBOD_BTN_TALK_RELEASE) {
            s_swallowed_talk = false;
        }
    }
    ui_unlock();
    return filtered;
}

uint32_t botbod_ui_filter_buttons(uint32_t raw_events, int *out_button_option,
                                  botbod_ui_approval_item_t *out_decided) {
    return botbod_ui_filter_buttons_at(raw_events, 0u, false, out_button_option, out_decided);
}

void botbod_ui_get_snapshot(botbod_ui_snapshot_t *out) {
    if (!out) {
        return;
    }
    memset(out, 0, sizeof(*out));
    ui_lock();
    copy_cstr(out->active_bot_id, sizeof(out->active_bot_id), s_active_bot_id);
    copy_cstr(out->active_bot_display, sizeof(out->active_bot_display), s_active_bot_display);
    out->has_approval = (s_q_count > 0);
    out->queue_len = s_q_count;
    if (s_q_count > 0) {
        out->current = s_queue[0];
        s_presented_card_version = s_queue[0].card_version;
        copy_cstr(s_presented_approval_id, sizeof(s_presented_approval_id),
                  s_queue[0].approval_id);
    } else {
        s_presented_card_version = 0u;
        s_presented_approval_id[0] = '\0';
    }
    copy_cstr(out->toast_text, sizeof(out->toast_text), s_toast_text);
    out->toast_seq = s_toast_seq;
    out->bots_rev = s_bots_rev;
    ui_unlock();
}

bool botbod_boot_self_check_ready(const botbod_boot_health_t *health) {
    if (!health) {
        return false;
    }
    /* 仅当 NVS 初始化、配置迁移、板级硬件、首帧渲染、界面与输入任务全数通过才确认 OTA 升级 */
    return health->nvs_ok &&
           health->config_migrated_cleanly &&
           health->board_ok &&
           health->first_frame_ok &&
           health->ui_menu_ok &&
           health->input_task_ok;
}

void botbod_audio_normalize_config(uint32_t raw_prebuf_ms,
                                   bool has_rebuf_ms, uint32_t raw_rebuf_ms,
                                   bool has_short_eos, bool short_eos_immediate,
                                   bool has_generation, uint32_t generation,
                                   botbod_audio_prebuf_cfg_t *io_cfg) {
    if (!io_cfg) {
        return;
    }
    uint32_t tier = BOTBOD_AUDIO_PREBUF_DEF_MS;
    if (raw_prebuf_ms == 120u || raw_prebuf_ms == 240u || raw_prebuf_ms == 560u) {
        tier = raw_prebuf_ms;
    } else if (raw_prebuf_ms > 0u) {
        if (raw_prebuf_ms < 180u) {
            tier = 120u;
        } else if (raw_prebuf_ms < 400u) {
            tier = 240u;
        } else {
            tier = 560u;
        }
    } else if (io_cfg->prebuf_ms == 120u || io_cfg->prebuf_ms == 240u || io_cfg->prebuf_ms == 560u) {
        tier = io_cfg->prebuf_ms;
    }
    io_cfg->prebuf_ms = tier;

    if (has_rebuf_ms) {
        uint32_t rb = raw_rebuf_ms;
        if (rb < BOTBOD_AUDIO_REBUF_MIN_MS) rb = BOTBOD_AUDIO_REBUF_MIN_MS;
        if (rb > BOTBOD_AUDIO_REBUF_MAX_MS) rb = BOTBOD_AUDIO_REBUF_MAX_MS;
        io_cfg->rebuf_ms = rb;
    } else {
        /* 未显式指定再蓄水水线时，按 120/240/560 三档自动匹配 100/180/320 ms 推荐水线 */
        io_cfg->rebuf_ms = (tier == 120u) ? 100u : ((tier == 240u) ? 180u : 320u);
    }

    if (has_short_eos) {
        io_cfg->short_eos_immediate = short_eos_immediate;
    }
    if (has_generation) {
        io_cfg->generation = generation;
    }
}

static bool audio_host_is_private_ipv4(const char *host) {
    if (!host || !host[0]) {
        return false;
    }
    unsigned int parts[4] = {0u, 0u, 0u, 0u};
    size_t idx = 0u;
    const char *p = host;
    while (*p != '\0') {
        if (idx >= 4u || *p < '0' || *p > '9') {
            return false;
        }
        unsigned int val = 0u;
        size_t digits = 0u;
        while (*p >= '0' && *p <= '9') {
            val = val * 10u + (unsigned int)(*p - '0');
            if (val > 255u) {
                return false;
            }
            p++;
            digits++;
        }
        if (digits == 0u) {
            return false;
        }
        parts[idx++] = val;
        if (*p == '.') {
            p++;
            if (*p == '\0') {
                return false;
            }
        } else if (*p != '\0') {
            return false;
        }
    }
    if (idx != 4u) {
        return false;
    }
    if (parts[0] == 127u || parts[0] == 10u) {
        return true;
    }
    if (parts[0] == 192u && parts[1] == 168u) {
        return true;
    }
    if (parts[0] == 169u && parts[1] == 254u) {
        return true;
    }
    if (parts[0] == 172u && parts[1] >= 16u && parts[1] <= 31u) {
        return true;
    }
    return false;
}

bool botbod_audio_is_wan_ws_url(const char *ws_url) {
    if (!ws_url || !ws_url[0]) {
        return false;
    }
    /* 仅加密公网连接视为跨网链路；明文 ws:// 统一按局域网低延迟链路处理 */
    if (!((ws_url[0] == 'w' || ws_url[0] == 'W') &&
          (ws_url[1] == 's' || ws_url[1] == 'S') &&
          (ws_url[2] == 's' || ws_url[2] == 'S') &&
          ws_url[3] == ':' && ws_url[4] == '/' && ws_url[5] == '/')) {
        return false;
    }
    const char *p = ws_url + 6;
    char host[128];
    size_t hlen = 0u;
    if (*p == '[') {
        p++;
        while (*p && *p != ']' && hlen + 1u < sizeof(host)) {
            char c = *p++;
            if (c >= 'A' && c <= 'Z') c = (char)(c - 'A' + 'a');
            host[hlen++] = c;
        }
    } else {
        while (*p && *p != '/' && *p != '?' && *p != '#' && *p != ':' && hlen + 1u < sizeof(host)) {
            char c = *p++;
            if (c >= 'A' && c <= 'Z') c = (char)(c - 'A' + 'a');
            host[hlen++] = c;
        }
    }
    host[hlen] = '\0';
    if (hlen == 0u) {
        return false;
    }
    if (strcmp(host, "localhost") == 0 ||
        strcmp(host, "::1") == 0 ||
        strcmp(host, "0:0:0:0:0:0:0:1") == 0) {
        return false;
    }
    if (hlen > 6u && strcmp(host + hlen - 6u, ".local") == 0) {
        return false;
    }
    if (audio_host_is_private_ipv4(host)) {
        return false;
    }
    return true;
}

void botbod_audio_select_default_profile(const char *ws_url,
                                         botbod_audio_prebuf_cfg_t *out_cfg) {
    if (!out_cfg) {
        return;
    }
    out_cfg->short_eos_immediate = true;
    out_cfg->generation = 0u;
    if (botbod_audio_is_wan_ws_url(ws_url)) {
        /* 跨洋/公网 WSS 连接默认采用抗抖动高水线，无需等待旧中枢下发 audio.config */
        out_cfg->prebuf_ms = BOTBOD_AUDIO_PREBUF_MAX_MS;
        out_cfg->rebuf_ms = 320u;
    } else {
        out_cfg->prebuf_ms = BOTBOD_AUDIO_PREBUF_DEF_MS;
        out_cfg->rebuf_ms = BOTBOD_AUDIO_REBUF_DEF_MS;
    }
}

bool botbod_audio_escalate_on_underrun(botbod_audio_prebuf_cfg_t *io_cfg) {
    if (!io_cfg) {
        return false;
    }
    uint32_t old_pre = io_cfg->prebuf_ms;
    uint32_t old_re = io_cfg->rebuf_ms;
    if (io_cfg->prebuf_ms < BOTBOD_AUDIO_PREBUF_DEF_MS) {
        io_cfg->prebuf_ms = BOTBOD_AUDIO_PREBUF_DEF_MS;
        if (io_cfg->rebuf_ms < BOTBOD_AUDIO_REBUF_DEF_MS) {
            io_cfg->rebuf_ms = BOTBOD_AUDIO_REBUF_DEF_MS;
        }
    } else if (io_cfg->prebuf_ms < BOTBOD_AUDIO_PREBUF_MAX_MS) {
        io_cfg->prebuf_ms = BOTBOD_AUDIO_PREBUF_MAX_MS;
        if (io_cfg->rebuf_ms < 320u) {
            io_cfg->rebuf_ms = 320u;
        }
    } else if (io_cfg->rebuf_ms < 420u) {
        io_cfg->rebuf_ms = 420u;
    } else if (io_cfg->rebuf_ms < BOTBOD_AUDIO_REBUF_MAX_MS) {
        io_cfg->rebuf_ms = BOTBOD_AUDIO_REBUF_MAX_MS;
    }
    return (io_cfg->prebuf_ms != old_pre || io_cfg->rebuf_ms != old_re);
}

bool botbod_audio_should_start_playout(size_t avail_samples,
                                       bool rebuffering,
                                       bool eos_seen,
                                       uint64_t age_ms,
                                       uint32_t sample_rate_hz,
                                       const botbod_audio_prebuf_cfg_t *cfg) {
    if (avail_samples == 0u) {
        return false;
    }
    uint32_t rate = (sample_rate_hz >= 8000u && sample_rate_hz <= 48000u)
                        ? sample_rate_hz
                        : 16000u;
    uint32_t target_ms = BOTBOD_AUDIO_PREBUF_DEF_MS;
    bool short_eos = true;
    if (cfg) {
        target_ms = rebuffering ? cfg->rebuf_ms : cfg->prebuf_ms;
        short_eos = cfg->short_eos_immediate;
    } else if (rebuffering) {
        target_ms = BOTBOD_AUDIO_REBUF_DEF_MS;
    }
    if (target_ms < BOTBOD_AUDIO_REBUF_MIN_MS) target_ms = BOTBOD_AUDIO_REBUF_MIN_MS;
    if (target_ms > BOTBOD_AUDIO_PREBUF_MAX_MS) target_ms = BOTBOD_AUDIO_PREBUF_MAX_MS;

    size_t target_samples = (size_t)(((uint64_t)target_ms * (uint64_t)rate) / 1000ULL);
    if (avail_samples >= target_samples) {
        return true;
    }
    if (eos_seen && short_eos) {
        return true;
    }
    return age_ms >= 750ULL;
}

void botbod_proactive_eval_policy(const botbod_proactive_notice_t *notice,
                                  bool local_dnd,
                                  bool screen_asleep,
                                  botbod_proactive_policy_t *out) {
    if (!out) {
        return;
    }
    bool silent_req = (notice != NULL) ? notice->silent_only : true;
    bool wake_req = (notice != NULL) ? notice->wake_screen : false;
    bool is_critical = (notice != NULL && strcmp(notice->urgency, "critical") == 0);

    out->allow_audio = (!silent_req && !local_dnd);
    /* 严守夜间免打扰不亮屏红线：wake_screen=false 绝不唤醒；本地免打扰开启时仅 critical 允许亮屏 */
    out->allow_wake_screen = (wake_req && (!local_dnd || is_critical));
    out->record_badge = true;
    out->ui_state = (!screen_asleep || out->allow_wake_screen) ? "shown" : "idle";
}

void botbod_audio_rx_gate_reset(botbod_audio_rx_gate_t *gate) {
    if (!gate) {
        return;
    }
    memset(gate, 0, sizeof(*gate));
}

void botbod_audio_rx_gate_on_user_stop_id(botbod_audio_rx_gate_t *gate,
                                          uint32_t cur_gen,
                                          const char *stream_id,
                                          uint64_t now_ms) {
    if (!gate) {
        return;
    }
    gate->user_stopped = true;
    gate->stopped_gen = cur_gen;
    gate->saw_eos_after_stop = false;
    gate->stop_ts_ms = now_ms;
    gate->stopped_id[0] = '\0';
    if (stream_id && stream_id[0] != '\0') {
        size_t n = strlen(stream_id);
        if (n >= sizeof(gate->stopped_id)) {
            n = sizeof(gate->stopped_id) - 1u;
        }
        memcpy(gate->stopped_id, stream_id, n);
        gate->stopped_id[n] = '\0';
    }
}

void botbod_audio_rx_gate_on_user_stop(botbod_audio_rx_gate_t *gate,
                                       uint32_t cur_gen,
                                       uint64_t now_ms) {
    botbod_audio_rx_gate_on_user_stop_id(gate, cur_gen, NULL, now_ms);
}

bool botbod_audio_rx_gate_is_stopped_stream(const botbod_audio_rx_gate_t *gate,
                                            const char *stream_id) {
    if (!gate || !gate->user_stopped || !stream_id || stream_id[0] == '\0') {
        return false;
    }
    if (gate->stopped_id[0] == '\0') {
        return false;
    }
    return strcmp(gate->stopped_id, stream_id) == 0;
}

bool botbod_audio_rx_gate_on_new_stream_id(botbod_audio_rx_gate_t *gate,
                                           uint32_t new_gen,
                                           const char *stream_id) {
    if (!gate || !gate->user_stopped) {
        return true;
    }
    bool same_stopped_id =
        (stream_id && stream_id[0] != '\0' &&
         gate->stopped_id[0] != '\0' &&
         strcmp(gate->stopped_id, stream_id) == 0);
    /* 同一被停声旧回合的滞后控制包绝不允许解锁门控，除非中枢下发了严格更大的新代次 */
    if (same_stopped_id && new_gen <= gate->stopped_gen) {
        return false;
    }
    if (new_gen > gate->stopped_gen) {
        gate->user_stopped = false;
        gate->saw_eos_after_stop = false;
        gate->stopped_id[0] = '\0';
        return true;
    }
    if (new_gen == 0u) {
        /* 未携带新代次时：若已知明确不同的新流标识，或停声时未记录流标识，则允许解锁 */
        bool has_distinct_new_id =
            (stream_id && stream_id[0] != '\0' && !same_stopped_id);
        if (has_distinct_new_id || gate->stopped_id[0] == '\0') {
            gate->user_stopped = false;
            gate->saw_eos_after_stop = false;
            gate->stopped_id[0] = '\0';
            return true;
        }
    }
    return false;
}

void botbod_audio_rx_gate_on_new_stream(botbod_audio_rx_gate_t *gate,
                                        uint32_t new_gen) {
    (void)botbod_audio_rx_gate_on_new_stream_id(gate, new_gen, NULL);
}

bool botbod_audio_rx_gate_allow_frame(botbod_audio_rx_gate_t *gate,
                                      uint32_t cur_gen,
                                      bool eos_flag,
                                      uint64_t now_ms) {
    if (!gate || !gate->user_stopped) {
        return true;
    }
    /* 已切到更新代次的新流，立即解除停声屏蔽 */
    if (cur_gen > gate->stopped_gen) {
        gate->user_stopped = false;
        gate->saw_eos_after_stop = false;
        gate->stopped_id[0] = '\0';
        return true;
    }
    /* 若此前已吃掉旧流尾包，下一帧属于新流则解除屏蔽 */
    if (gate->saw_eos_after_stop) {
        gate->user_stopped = false;
        gate->saw_eos_after_stop = false;
        gate->stopped_id[0] = '\0';
        return true;
    }
    /* 若超过 2.5 秒仍无旧尾帧且来了新帧，兜底放行避免永久静音 */
    if (now_ms > gate->stop_ts_ms && (now_ms - gate->stop_ts_ms) >= 2500ULL) {
        gate->user_stopped = false;
        gate->saw_eos_after_stop = false;
        gate->stopped_id[0] = '\0';
        return true;
    }
    /* 在途旧帧一律丢弃；看到旧流尾包仅记录标记，不放行该尾包本身 */
    if (eos_flag) {
        gate->saw_eos_after_stop = true;
    }
    return false;
}

uint8_t botbod_subtitle_page_for_playout(uint32_t played_samples,
                                         uint32_t sample_rate_hz,
                                         const uint32_t *page_dur_ms,
                                         uint8_t page_count,
                                         uint8_t current_page) {
    if (!page_dur_ms || page_count <= 1u) {
        return 0u;
    }
    uint8_t max_idx = (uint8_t)(page_count - 1u);
    if (current_page > max_idx) {
        current_page = max_idx;
    }
    uint32_t rate = (sample_rate_hz >= 8000u && sample_rate_hz <= 48000u)
                        ? sample_rate_hz
                        : 16000u;
    uint64_t played_ms = ((uint64_t)played_samples * 1000ULL) / (uint64_t)rate;
    uint64_t accum_ms = 0ULL;
    uint8_t target = 0u;
    for (uint8_t i = 0u; i < max_idx; ++i) {
        uint32_t dur = page_dur_ms[i];
        if (dur < 1200u) {
            dur = 1200u;
        }
        accum_ms += (uint64_t)dur;
        if (played_ms >= accum_ms) {
            target = (uint8_t)(i + 1u);
        } else {
            break;
        }
    }
    return (target > current_page) ? target : current_page;
}
