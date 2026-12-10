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
static size_t s_active_idx = 0;

static size_t s_q_count = 0;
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
    }
    s_active_idx = 0;
#ifdef ESP_PLATFORM
    if (s_queue)
#endif
    {
        memset(s_queue, 0, sizeof(botbod_ui_approval_item_t) * BOTBOD_APPROVAL_QUEUE_CAP);
    }
    s_q_count = 0;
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
            matched = true;
            break;
        }
    }
    if (!matched) {
        if (active_bot_id && active_bot_id[0]) {
            s_active_idx = 0;
            copy_cstr(s_active_bot_id, sizeof(s_active_bot_id), active_bot_id);
            copy_cstr(s_active_bot_display, sizeof(s_active_bot_display), active_bot_id);
        } else {
            s_active_idx = 0;
            copy_cstr(s_active_bot_id, sizeof(s_active_bot_id), s_bots[0].id);
            copy_cstr(s_active_bot_display, sizeof(s_active_bot_display), s_bots[0].display_name);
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
    for (size_t i = 0; i < s_bot_count; ++i) {
        if (strcmp(s_bots[i].id, bot_id) == 0) {
            s_active_idx = i;
            if (!display_name || !display_name[0]) {
                resolved_name = s_bots[i].display_name;
            }
            break;
        }
    }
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
    for (size_t i = pos + 1u; i < s_q_count; ++i) {
        s_queue[i - 1u] = s_queue[i];
    }
    s_q_count--;
    memset(&s_queue[s_q_count], 0, sizeof(s_queue[s_q_count]));
}

static bool decide_current_locked(int option_index,
                                  botbod_ui_approval_item_t *out_decided) {
    if (s_q_count == 0 || option_index < 0 ||
        (size_t)option_index >= s_queue[0].option_count) {
        return false;
    }
    s_queue[0].decided = true;
    if (out_decided) {
        *out_decided = s_queue[0];
    }
    pop_approval_at_locked(0u);
    return true;
}

bool botbod_ui_decide_current(int option_index,
                              botbod_ui_approval_item_t *out_decided) {
    ui_lock();
    bool ok = decide_current_locked(option_index, out_decided);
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
            pop_approval_at_locked(i);
            ui_unlock();
            return true;
        }
    }
    ui_unlock();
    return false;
}

size_t botbod_ui_expire_timeouts(uint64_t now_ms,
                                 botbod_ui_approval_item_t *out_expired,
                                 size_t max_expired) {
    ui_lock();
    size_t expired_n = 0;
    size_t write_idx = 0;
    for (size_t i = 0; i < s_q_count; ++i) {
        if (s_queue[i].deadline_ms > 0 && now_ms >= s_queue[i].deadline_ms) {
            s_queue[i].timed_out = true;
            if (out_expired && expired_n < max_expired) {
                out_expired[expired_n] = s_queue[i];
            }
            expired_n++;
        } else {
            if (write_idx != i) {
                s_queue[write_idx] = s_queue[i];
            }
            write_idx++;
        }
    }
    for (size_t i = write_idx; i < s_q_count; ++i) {
        memset(&s_queue[i], 0, sizeof(s_queue[i]));
    }
    s_q_count = write_idx;
    ui_unlock();
    return expired_n;
}

uint32_t botbod_ui_filter_buttons(uint32_t raw_events, int *out_button_option,
                                  botbod_ui_approval_item_t *out_decided) {
    if (out_button_option) {
        *out_button_option = -1;
    }
    uint32_t filtered = raw_events;

    ui_lock();
    /* 审批弹窗期间抢占物理按键：下方 BOOT 键（AUX）为允许（选项 0），上方 PWR 键（TALK）为拒绝（选项 1） */
    if (s_q_count > 0) {
        bool has_aux = (raw_events & BOTBOD_BTN_AUX_PRESS) != 0u;
        bool has_talk = (raw_events & BOTBOD_BTN_TALK_PRESS) != 0u;
        if (has_aux || has_talk) {
            int chosen = has_aux ? 0 : 1;
            if (decide_current_locked(chosen, out_decided) && out_button_option) {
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
    }
    copy_cstr(out->toast_text, sizeof(out->toast_text), s_toast_text);
    out->toast_seq = s_toast_seq;
    out->bots_rev = s_bots_rev;
    ui_unlock();
}
