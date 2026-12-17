/*
 * Copyright (c) BotBod Contributors
 * 纯自主 Wi-Fi 配网、/device_token/mint 与 /refresh 令牌生命周期管理、BBP-Lite/1.0 客户端
 * 复用本仓零堆分配 libbbp_lite 协议核（零外部私有 SDK 依赖）
 * SPDX-License-Identifier: Apache-2.0
 */

#include "board_hal.h"
#include "botbod_app_shared.h"
#include "botbod_core.h"
#include "botbod_i18n.h"

#include <stdatomic.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "bbp_lite/bbp_audio.h"
#include "bbp_lite/bbp_client.h"
#include "bbp_lite/bbp_codec.h"
#include "cJSON.h"
#include "esp_app_desc.h"
#include "esp_crt_bundle.h"
#include "esp_event.h"
#include "esp_heap_caps.h"
#include "esp_http_client.h"
#include "esp_log.h"
#include "esp_mac.h"
#include "esp_netif.h"
#include "esp_netif_sntp.h"
#include "esp_system.h"
#include "esp_timer.h"
#include "esp_websocket_client.h"
#include "esp_wifi.h"
#include "freertos/FreeRTOS.h"
#include "freertos/event_groups.h"
#include "freertos/semphr.h"
#include "freertos/task.h"
#include "nvs.h"

static const char *TAG = "botbod.net.bbp";

#define BOTBOD_NVS_NS           "botbod"
#define BOTBOD_NVS_ACCESS_TOK   "bb_acc_tok"
#define BOTBOD_NVS_REFRESH_TOK  "bb_ref_tok"
#define BOTBOD_NVS_TOKEN_TTL    "bb_tok_ttl"
#define BOTBOD_NVS_HUB_URL      "bb_hub_url"
#define BOTBOD_NVS_DEVICE_ID    "bb_device_id"
#define BOTBOD_NVS_WIFI_SSID    "bb_wifi_ssid"
#define BOTBOD_NVS_WIFI_PASS    "bb_wifi_pass"

#define WIFI_CONNECTED_BIT              BIT0
#define BOTBOD_WS_CLIENT_BUF_SIZE       8192
#define BOTBOD_WS_CLIENT_TASK_STACK     10240 /* TLS 1.3 + X.509 根证书束校验需 >=10 KB 栈防 WSS 握手溢出 */
/* 优先级低于 bb_avatar(4) 与 bb_lvgl(5)，杜绝后台 HTTPS/WSS TLS 1.3 握手抢占 60 FPS 动画渲染；
 * WSS 仅在 WEBSOCKET_EVENT_CONNECTED 建连成功后临时升至 6 保障全双工语音收发，断开/重连前立即降回 3。 */
#define BOTBOD_NET_BBP_TASK_PRIO        2
#define BOTBOD_WS_HANDSHAKE_TASK_PRIO   3
#define BOTBOD_WS_ACTIVE_TASK_PRIO      6
#define BOTBOD_WS_STABLE_SESSION_MS     10000ULL
#define BOTBOD_WS_REASM_CAP             32768u
#define BOTBOD_WS_TX_INLINE_CAP         384u
#define BOTBOD_WS_SEND_TEXT_TIMEOUT_MS  3000u
#define BOTBOD_WS_SEND_AUDIO_TIMEOUT_MS 4000u
#define BOTBOD_WS_SEND_EOS_TIMEOUT_MS   3000u
#define BOTBOD_VOICE_TX_QUEUE_CAP       64u
#define BOTBOD_VOICE_TX_MAX_SAMPLES     320u
#define BOTBOD_VOICE_TX_BATCH_FRAMES    3u   /* 单回合 3x20ms=60ms(1920B>1440B MSS)，击碎 TCP Nagle+Delayed ACK 死锁 */
#define BOTBOD_VOICE_TX_LIVE_BATCH      2u   /* 实时语音通话 2x20ms=40ms(1280B)，对齐下行切片兼顾低延迟与零分片 */
#define BOTBOD_VOICE_TX_FRAME_BUF_CAP   4112u
#define BOTBOD_VOICE_TX_TASK_STACK      5120u
#define BOTBOD_AUDIO_RX_RING_SAMPLES         196608u /* 384 KB PSRAM = 12.288 秒 @ 16 kHz 单声道跨洋公网防抖大水池 */
#define BOTBOD_AUDIO_RX_SAMPLE_RATE_HZ       16000u  /* 下行 I2S 统一播报采样率（Hz） */
#define BOTBOD_AUDIO_RX_PREBUF_SAMPLES       (BOTBOD_AUDIO_PREBUF_DEF_MS * 16u) /* 默认 240 ms 自适应预缓冲（支持 120/240/560 动态调档，短句遇 EOS 立即开播） */
#define BOTBOD_AUDIO_RX_REBUF_SAMPLES        (BOTBOD_AUDIO_REBUF_DEF_MS * 16u)  /* 默认 180 ms 欠载平滑再蓄水水线（80..560 动态调档） */
#define BOTBOD_AUDIO_RX_CHUNK_SAMPLES        320u    /* 20 ms 稳态颗粒喂入 I2S 硬件 */
#define BOTBOD_AUDIO_RX_PROGRESS_INTERVAL_MS 200ULL  /* 真实播放采样时钟周期遥测间隔（毫秒） */
#define BOTBOD_AUDIO_RX_PROGRESS_TIMEOUT_MS  250u    /* 周期遥测短超时，绝不拖慢 I2S 实时播放 */
#define BOTBOD_AUDIO_RX_TASK_STACK           5120u

static EventGroupHandle_t s_wifi_ev = NULL;
static SemaphoreHandle_t s_act_sem = NULL;
static StaticSemaphore_t s_net_tx_mutex_buf;
static SemaphoreHandle_t s_net_tx_mutex = NULL;
static StaticSemaphore_t s_ws_lifecycle_mutex_buf;
static SemaphoreHandle_t s_ws_lifecycle_mutex = NULL;
static StaticSemaphore_t s_hub_cache_mutex_buf;
static SemaphoreHandle_t s_hub_cache_mutex = NULL;
static char s_cached_hub_url[BOTBOD_HUB_URL_MAX] = "";

static atomic_bool s_wifi_connected = ATOMIC_VAR_INIT(false);
static atomic_bool s_ws_connected = ATOMIC_VAR_INIT(false);
static atomic_bool s_voice_turn_reset_pending = ATOMIC_VAR_INIT(false);
static atomic_int s_ws_inflight_tx = ATOMIC_VAR_INIT(0);
static char s_node_id[BOTBOD_NODE_ID_MAX + 1] = "bb-175c-default";
static char s_fw_version[32] = "0.3.0";
static int64_t s_token_expires_at_ms = 0;
static atomic_bool s_force_token_refresh = ATOMIC_VAR_INIT(false);
static atomic_int s_ws_consec_errors = ATOMIC_VAR_INIT(0);
static esp_timer_handle_t s_restart_timer = NULL;

/* 无锁跨线程事件槽：由 ws_event_handler / wifi_event_handler / 串口回调写入，
 * 统一由 bb_net_bbp 单线程消费并驱动 s_net_retry 状态机，严禁在 WS 回调内加锁。 */
static uint32_t s_ws_gen_seq = 0u;
static atomic_uint_fast32_t s_ws_active_gen = ATOMIC_VAR_INIT(0u);
static atomic_uint_fast32_t s_ws_entered_gen = ATOMIC_VAR_INIT(0u);
static atomic_uintptr_t s_ws_task_handle = ATOMIC_VAR_INIT(0u);
static char s_ws_task_name_slots[4][16];
static char s_ws_active_task_name[16] = "";
static atomic_bool s_ws_needs_reap = ATOMIC_VAR_INIT(false);
static atomic_bool s_ws_stop_for_wifi = ATOMIC_VAR_INIT(false);
static atomic_int s_ws_last_err_http = ATOMIC_VAR_INIT(0);
static atomic_bool s_ws_last_err_handshake = ATOMIC_VAR_INIT(false);
static atomic_uint_fast64_t s_ws_connected_since_ms = ATOMIC_VAR_INIT(0u);
static atomic_uint_fast64_t s_ws_disconnected_ms = ATOMIC_VAR_INIT(0u);
static atomic_bool s_ws_connected_evt_pending = ATOMIC_VAR_INIT(false);
static atomic_bool s_ws_auth_stopped = ATOMIC_VAR_INIT(false);
static atomic_uint_fast32_t s_token_epoch = ATOMIC_VAR_INIT(0u);
static atomic_bool s_retry_reset_cleared = ATOMIC_VAR_INIT(false);
static atomic_bool s_retry_reset_token = ATOMIC_VAR_INIT(false);
static atomic_uint_fast64_t s_token_pair_updated_ms = ATOMIC_VAR_INIT(0u);
static atomic_int_fast64_t s_token_pair_updated_ttl_s = ATOMIC_VAR_INIT(3600);
static atomic_bool s_wifi_got_ip_pending = ATOMIC_VAR_INIT(false);
static atomic_bool s_activate_reset_backoff = ATOMIC_VAR_INIT(false);
static botbod_net_retry_t s_net_retry;
static uint64_t s_activate_next_ms = 0ULL;
static bool s_auth_stopped_logged = false;

static esp_websocket_client_handle_t s_ws = NULL;
static bbp_client_ctx_t *s_bbp_ctx = NULL;
static bbp_queue_item_t *s_bbp_slots = NULL;
static bbp_envelope_t *s_tx_env = NULL;
static bbp_envelope_t *s_rx_env = NULL;
static char *s_json_scratch = NULL;
static uint8_t *s_ws_reasm_buf = NULL;
static botbod_ws_reasm_t s_ws_reasm;
/* 供单线程 ws_event_handler 复用的 PSRAM 临时槽位，避免在 WebSocket 任务栈分配 >2 KB 对象 */
static botbod_ui_approval_item_t *s_ws_approval_tmp = NULL;
static botbod_ui_bot_entry_t *s_ws_bots_tmp = NULL;
static uint32_t s_turn_counter = 0;
static uint32_t s_audio_seq = 0;
static char s_active_turn_id[48] = "";
static char s_stream_sub_turn_id[64] = "";
static char s_stream_sub_buf[640] = "";
static uint64_t s_last_tx_err_log_ms = 0ULL;

/* PSRAM 异步语音上行环形队列：把 50Hz 录音采集/物理按键与 TCP 网络发送彻底解耦 */
typedef enum {
    WS_VTX_BEGIN = 1,
    WS_VTX_PCM = 2,
    WS_VTX_END = 3,
    WS_VTX_CANCEL = 4,
    WS_VTX_VS_OPEN = 5,
    WS_VTX_VS_BARGE_IN = 6,
    WS_VTX_VS_CLOSE = 7,
} ws_voice_tx_kind_t;

typedef struct {
    uint8_t kind;
    bool eos;
    uint16_t samples;
    union {
        int16_t pcm[BOTBOD_VOICE_TX_MAX_SAMPLES];
        struct {
            char session_id[BOTBOD_VS_SESSION_ID_MAX];
            char bot_id[BOTBOD_BOT_ID_MAX + 1];
            char reason[48];
        } vs;
    } u;
} ws_voice_tx_item_t;

/* voice.session 全双工实时语音通话上下文（短持锁 + 原子快读，严守零跨锁死锁红线） */
static StaticSemaphore_t s_vs_mutex_buf;
static SemaphoreHandle_t s_vs_mutex = NULL;
static botbod_voice_session_sm_t s_vs_sm;
static atomic_bool s_vs_active = ATOMIC_VAR_INIT(false);
static atomic_bool s_vs_open = ATOMIC_VAR_INIT(false);
static atomic_bool s_vs_echo_gated = ATOMIC_VAR_INIT(false);
static atomic_bool s_vs_reset_pending = ATOMIC_VAR_INIT(false);
static atomic_bool s_vs_clear_rejected_pending = ATOMIC_VAR_INIT(false);
static atomic_bool s_ws_is_wan = ATOMIC_VAR_INIT(false);
static bool s_vs_prebuf_overridden = false;
static uint32_t s_vs_saved_prebuf_ms = BOTBOD_AUDIO_PREBUF_DEF_MS;
static uint32_t s_vs_saved_rebuf_ms = BOTBOD_AUDIO_REBUF_DEF_MS;

static StaticSemaphore_t s_vtx_mutex_buf;
static SemaphoreHandle_t s_vtx_mutex = NULL;
static SemaphoreHandle_t s_vtx_sem = NULL;
static ws_voice_tx_item_t *s_vtx_ring = NULL;
static ws_voice_tx_item_t *s_vtx_cur = NULL;
static int16_t *s_vtx_batch_pcm = NULL;
static uint8_t *s_vtx_frame_buf = NULL;
static size_t s_vtx_head = 0u;
static size_t s_vtx_tail = 0u;
static size_t s_vtx_count = 0u;
static atomic_bool s_vtx_busy = ATOMIC_VAR_INIT(false);
static atomic_uint_fast32_t s_vtx_clear_gen = ATOMIC_VAR_INIT(0u);
static uint32_t s_vtx_dropped = 0u;
static uint32_t s_audio_ts_ms = 0u;

/* PSRAM 异步下行音频播放环形队列：彻底解耦 WebSocket 收包与阻塞 I2S 写，根治播报一卡一卡 */
static StaticSemaphore_t s_arx_mutex_buf;
static SemaphoreHandle_t s_arx_mutex = NULL;
static SemaphoreHandle_t s_arx_sem = NULL;
static int16_t *s_arx_ring = NULL;
static size_t s_arx_head = 0u;
static size_t s_arx_tail = 0u;
static size_t s_arx_count = 0u;
static bool s_arx_eos_seen = false;
static uint64_t s_arx_last_push_ms = 0ULL;
static char s_arx_msg_id[64] = "";
static char s_arx_expected_msg_id[64] = "";
static uint32_t s_arx_anon_seq = 0u;
static botbod_audio_rx_gate_t s_arx_gate = {0};
static uint32_t s_arx_stream_seq = 0u;
static uint32_t s_arx_stream_played_samples = 0u;
static uint32_t s_arx_stream_underruns = 0u;
static atomic_bool s_arx_playing = ATOMIC_VAR_INIT(false);
static atomic_bool s_arx_has_audio = ATOMIC_VAR_INIT(false);
static atomic_bool s_arx_rebuffering = ATOMIC_VAR_INIT(false);
static atomic_uint_fast32_t s_arx_prebuf_ms = ATOMIC_VAR_INIT(BOTBOD_AUDIO_PREBUF_DEF_MS);
static atomic_uint_fast32_t s_arx_rebuf_ms = ATOMIC_VAR_INIT(BOTBOD_AUDIO_REBUF_DEF_MS);
static atomic_bool s_arx_short_eos_immediate = ATOMIC_VAR_INIT(true);
static atomic_uint_fast32_t s_arx_gen = ATOMIC_VAR_INIT(0u);
static atomic_uint_fast32_t s_arx_underruns = ATOMIC_VAR_INIT(0u);
static atomic_uint_fast32_t s_arx_overflows = ATOMIC_VAR_INIT(0u);
/* 仅当对端中枢下发过 audio.config 协商确认后才上报 audio.progress / audio.played，确保 100% 兼容旧云端 */
static atomic_bool s_hub_supports_audio_telemetry = ATOMIC_VAR_INIT(false);

/* 零阻塞异步音频遥测通道：彻底将 WebSocket 发送移出实时 I2S 放音线程 audio_play_task */
#define BOTBOD_AUDIO_TELEM_PLAYED_CAP 4u

typedef struct {
    bool pending;
    char message_id[64];
    uint32_t generation;
    uint32_t played_samples;
    uint32_t buffer_ms;
    uint32_t underruns;
    char state[24];
} audio_progress_telem_t;

typedef struct {
    char message_id[64];
    uint32_t generation;
    uint32_t played_samples;
    uint32_t buffer_ms;
    uint32_t underruns;
    bool stopped_by_user;
    uint32_t prebuf_ms;
} audio_played_telem_t;

static StaticSemaphore_t s_audio_telem_mutex_buf;
static SemaphoreHandle_t s_audio_telem_mutex = NULL;
static audio_progress_telem_t s_audio_telem_prog = {0};
static audio_played_telem_t s_audio_telem_played[BOTBOD_AUDIO_TELEM_PLAYED_CAP];
static size_t s_audio_telem_played_head = 0u;
static size_t s_audio_telem_played_tail = 0u;
static size_t s_audio_telem_played_count = 0u;

static uint64_t now_ms(void) {
    return (uint64_t)(esp_timer_get_time() / 1000LL);
}

static void net_tx_lock(void) {
    if (!s_net_tx_mutex) {
        s_net_tx_mutex = xSemaphoreCreateMutexStatic(&s_net_tx_mutex_buf);
    }
    if (s_net_tx_mutex) {
        xSemaphoreTake(s_net_tx_mutex, portMAX_DELAY);
    }
}

static void net_tx_unlock(void) {
    if (s_net_tx_mutex) {
        xSemaphoreGive(s_net_tx_mutex);
    }
}

static void ws_lifecycle_lock(void) {
    if (!s_ws_lifecycle_mutex) {
        s_ws_lifecycle_mutex = xSemaphoreCreateMutexStatic(&s_ws_lifecycle_mutex_buf);
    }
    if (s_ws_lifecycle_mutex) {
        xSemaphoreTake(s_ws_lifecycle_mutex, portMAX_DELAY);
    }
}

static void ws_lifecycle_unlock(void) {
    if (s_ws_lifecycle_mutex) {
        xSemaphoreGive(s_ws_lifecycle_mutex);
    }
}

static void net_wipe_mem(void *ptr, size_t len) {
    volatile unsigned char *p = (volatile unsigned char *)ptr;
    while (len-- > 0u) {
        *p++ = 0u;
    }
}

bool botbod_net_nvs_get_str(const char *key, char *out, size_t cap) {
    if (!key || !out || cap == 0) {
        return false;
    }
    nvs_handle_t h;
    if (nvs_open(BOTBOD_NVS_NS, NVS_READONLY, &h) != ESP_OK) {
        out[0] = '\0';
        return false;
    }
    size_t len = cap;
    esp_err_t err = nvs_get_str(h, key, out, &len);
    nvs_close(h);
    if (err != ESP_OK) {
        out[0] = '\0';
        return false;
    }
    return true;
}

static void hub_cache_update(const char *val) {
    if (!s_hub_cache_mutex) {
        s_hub_cache_mutex = xSemaphoreCreateMutexStatic(&s_hub_cache_mutex_buf);
    }
    if (s_hub_cache_mutex) {
        xSemaphoreTake(s_hub_cache_mutex, portMAX_DELAY);
    }
    if (val && val[0]) {
        snprintf(s_cached_hub_url, sizeof(s_cached_hub_url), "%s", val);
    } else {
        s_cached_hub_url[0] = '\0';
    }
    if (s_hub_cache_mutex) {
        xSemaphoreGive(s_hub_cache_mutex);
    }
}

bool botbod_net_nvs_set_str(const char *key, const char *val) {
    if (!key || !val) {
        return false;
    }
    nvs_handle_t h;
    if (nvs_open(BOTBOD_NVS_NS, NVS_READWRITE, &h) != ESP_OK) {
        return false;
    }
    esp_err_t err = nvs_set_str(h, key, val);
    if (err == ESP_OK) {
        err = nvs_commit(h);
    }
    nvs_close(h);
    if (err == ESP_OK && strcmp(key, BOTBOD_NVS_HUB_URL) == 0) {
        hub_cache_update(val);
    }
    return err == ESP_OK;
}

bool botbod_net_nvs_get_int(const char *key, int default_val, int *out_val) {
    char buf[24] = "";
    if (!botbod_net_nvs_get_str(key, buf, sizeof(buf)) || buf[0] == '\0') {
        if (out_val) {
            *out_val = default_val;
        }
        return false;
    }
    if (out_val) {
        *out_val = atoi(buf);
    }
    return true;
}

bool botbod_net_nvs_set_int(const char *key, int val) {
    char buf[24];
    snprintf(buf, sizeof(buf), "%d", val);
    return botbod_net_nvs_set_str(key, buf);
}

static bool nvs_erase_key_impl(const char *key) {
    if (!key) {
        return false;
    }
    nvs_handle_t h;
    if (nvs_open(BOTBOD_NVS_NS, NVS_READWRITE, &h) != ESP_OK) {
        return false;
    }
    esp_err_t err = nvs_erase_key(h, key);
    if (err == ESP_OK) {
        nvs_commit(h);
        if (strcmp(key, BOTBOD_NVS_HUB_URL) == 0) {
            hub_cache_update("");
        }
    }
    nvs_close(h);
    return err == ESP_OK || err == ESP_ERR_NVS_NOT_FOUND;
}

typedef struct {
    esp_websocket_client_handle_t ws;
    char inline_buf[BOTBOD_WS_TX_INLINE_CAP];
    char *heap_buf;
    size_t len;
} ws_detached_tx_t;

static esp_websocket_client_handle_t ws_tx_acquire_locked(void) {
    if (!s_ws || !atomic_load(&s_ws_connected)) {
        return NULL;
    }
    atomic_fetch_add(&s_ws_inflight_tx, 1);
    return s_ws;
}

static void ws_tx_release(void) {
    atomic_fetch_sub(&s_ws_inflight_tx, 1);
}

static void apply_pending_voice_reset_locked(void) {
    if (atomic_exchange(&s_voice_turn_reset_pending, false)) {
        s_active_turn_id[0] = '\0';
    }
}

static void ws_tx_prepare_text_locked(ws_detached_tx_t *tx, const char *data, size_t len) {
    memset(tx, 0, sizeof(*tx));
    if (!data || len == 0u) {
        return;
    }
    esp_websocket_client_handle_t ws = ws_tx_acquire_locked();
    if (!ws) {
        return;
    }
    if (len < sizeof(tx->inline_buf)) {
        memcpy(tx->inline_buf, data, len);
        tx->inline_buf[len] = '\0';
        tx->ws = ws;
        tx->len = len;
        return;
    }
    char *buf = heap_caps_malloc(len + 1u, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    if (!buf) {
        buf = malloc(len + 1u);
    }
    if (!buf) {
        ws_tx_release();
        return;
    }
    memcpy(buf, data, len);
    buf[len] = '\0';
    tx->heap_buf = buf;
    tx->ws = ws;
    tx->len = len;
}

static void ws_tx_prepare_envelope_locked(ws_detached_tx_t *tx, const bbp_envelope_t *env) {
    memset(tx, 0, sizeof(*tx));
    if (!env || !s_ws || !atomic_load(&s_ws_connected) || !s_json_scratch) {
        return;
    }
    size_t out_len = 0u;
    if (bbp_envelope_encode(env, s_json_scratch, 8192u, &out_len) == BBP_OK && out_len > 0u) {
        ws_tx_prepare_text_locked(tx, s_json_scratch, out_len);
    }
}

static void ws_tx_commit_text(ws_detached_tx_t *tx, uint32_t timeout_ms) {
    if (!tx || !tx->ws) {
        return;
    }
    const char *payload = tx->heap_buf ? tx->heap_buf : tx->inline_buf;
    if (payload && tx->len > 0u) {
        int sent = esp_websocket_client_send_text(tx->ws, payload, (int)tx->len,
                                                  pdMS_TO_TICKS(timeout_ms));
        if (sent < 0) {
            uint64_t t_now = now_ms();
            if (t_now - s_last_tx_err_log_ms >= 1500ULL) {
                s_last_tx_err_log_ms = t_now;
                ESP_LOGW(TAG, "WSS 文本帧发送失败 (len=%u, ret=%d, timeout=%ums)",
                         (unsigned)tx->len, sent, (unsigned)timeout_ms);
            }
        }
    }
    if (tx->heap_buf) {
        heap_caps_free(tx->heap_buf);
        tx->heap_buf = NULL;
    }
    tx->ws = NULL;
    tx->len = 0u;
    ws_tx_release();
}

static void ws_voice_frame_send_detached(esp_websocket_client_handle_t ws,
                                         uint32_t seq_now,
                                         uint32_t ts_ms_now,
                                         uint8_t frame_ms,
                                         const int16_t *pcm,
                                         size_t samples,
                                         bool eos,
                                         uint32_t timeout_ms) {
    if (!ws) {
        return;
    }
    size_t payload_bytes = (pcm && samples > 0u) ? samples * sizeof(int16_t) : 0u;
    if (payload_bytes > 4096u) {
        payload_bytes = 4096u;
    }
    uint8_t valid_fms = (frame_ms == 10u || frame_ms == 20u || frame_ms == 40u || frame_ms == 60u)
                            ? frame_ms
                            : 20u;
    bbp_audio_header_t hdr = {
        .version = BBP_AUDIO_VERSION_1,
        .end_of_stream = eos,
        .offline_replay = false,
        .codec = BBP_CODEC_PCM16LE,
        .sample_rate_hz = 16000u,
        .channels = 1u,
        .frame_ms = valid_fms,
        .payload_len = (uint16_t)payload_bytes,
        .seq = seq_now,
        .timestamp_ms = ts_ms_now,
    };
    uint8_t *dst = s_vtx_frame_buf;
    size_t dst_cap = dst ? BOTBOD_VOICE_TX_FRAME_BUF_CAP : 0u;
    uint8_t *heap_dst = NULL;
    if (!dst || payload_bytes + BBP_AUDIO_HEADER_SIZE > dst_cap) {
        dst_cap = payload_bytes + BBP_AUDIO_HEADER_SIZE;
        heap_dst = heap_caps_malloc(dst_cap, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
        if (!heap_dst) {
            heap_dst = malloc(dst_cap);
        }
        if (!heap_dst) {
            ws_tx_release();
            return;
        }
        dst = heap_dst;
    }
    size_t frame_len = 0u;
    if (bbp_audio_frame_pack(&hdr, (const uint8_t *)pcm, dst, dst_cap, &frame_len) == BBP_OK) {
        int sent = esp_websocket_client_send_bin(ws, (const char *)dst, (int)frame_len,
                                                 pdMS_TO_TICKS(timeout_ms));
        if (sent < 0) {
            uint64_t t_now = now_ms();
            if (t_now - s_last_tx_err_log_ms >= 1500ULL) {
                s_last_tx_err_log_ms = t_now;
                ESP_LOGW(TAG, "WSS 语音帧发送失败 (seq=%lu, len=%u, eos=%d, ret=%d, timeout=%ums)",
                         (unsigned long)seq_now, (unsigned)frame_len, eos ? 1 : 0,
                         sent, (unsigned)timeout_ms);
            }
        }
    }
    if (heap_dst) {
        heap_caps_free(heap_dst);
    }
    ws_tx_release();
}

static void stop_ws_safe_ex(bool expect_self_exit) {
    ws_lifecycle_lock();
    esp_websocket_client_handle_t ws_to_stop = NULL;
    char task_name_copy[16] = "";
    uint32_t gen_copy = 0u;
    net_tx_lock();
    ws_to_stop = s_ws;
    s_ws = NULL;
    gen_copy = (uint32_t)atomic_exchange(&s_ws_active_gen, 0u);
    snprintf(task_name_copy, sizeof(task_name_copy), "%s", s_ws_active_task_name);
    s_ws_active_task_name[0] = '\0';
    atomic_store(&s_ws_connected, false);
    atomic_store(&s_ws_needs_reap, false);
    atomic_store(&s_voice_turn_reset_pending, true);
    atomic_store_explicit(&s_vs_active, false, memory_order_release);
    atomic_store_explicit(&s_vs_open, false, memory_order_release);
    atomic_store_explicit(&s_vs_echo_gated, false, memory_order_release);
    atomic_store_explicit(&s_vs_reset_pending, true, memory_order_release);
    s_active_turn_id[0] = '\0';
    net_tx_unlock();

    if (ws_to_stop) {
        /* 等待锁外发送全部退出后再销毁句柄，覆盖 4000ms 音频发送超时，杜绝释放后使用与死锁 */
        for (int i = 0; i < 420 && atomic_load(&s_ws_inflight_tx) > 0; ++i) {
            vTaskDelay(pdMS_TO_TICKS(10));
        }
        bool task_gone = false;
        if (expect_self_exit && task_name_copy[0] != '\0') {
            /* disable_auto_reconnect 断连后任务会在 ~15ms 内自行置 run=false 并退出，短等可避免误报警告 */
            for (int i = 0; i < 30; ++i) {
                if (xTaskGetHandle(task_name_copy) == NULL) {
                    task_gone = true;
                    break;
                }
                vTaskDelay(pdMS_TO_TICKS(5));
            }
        }
        if (!task_gone) {
            esp_err_t stop_err = esp_websocket_client_stop(ws_to_stop);
            if (stop_err != ESP_OK && task_name_copy[0] != '\0' &&
                gen_copy != 0u && atomic_load(&s_ws_entered_gen) != gen_copy) {
                /* 若任务刚被 xTaskCreate 尚未执行到 client->run = true，短等其进入事件或自行退出后再停一次 */
                for (int i = 0;
                     i < 50 && atomic_load(&s_ws_entered_gen) != gen_copy &&
                     xTaskGetHandle(task_name_copy) != NULL;
                     ++i) {
                    vTaskDelay(pdMS_TO_TICKS(10));
                }
                if (xTaskGetHandle(task_name_copy) != NULL) {
                    (void)esp_websocket_client_stop(ws_to_stop);
                }
            }
        }
        /* 上游 esp_websocket_client_task 在置位 STOPPED_BIT 后仍会读写 client->state 与
         * selected_for_destroying，无论 stop 返回成功与否均须确认任务已进入 vTaskDelete 再 destroy。 */
        bool safe_to_destroy = true;
        if (task_name_copy[0] != '\0' && !task_gone) {
            safe_to_destroy = false;
            for (int i = 0; i < 2500; ++i) {
                if (xTaskGetHandle(task_name_copy) == NULL) {
                    safe_to_destroy = true;
                    break;
                }
                vTaskDelay(pdMS_TO_TICKS(10));
            }
        }
        vTaskDelay(1);
        if (safe_to_destroy) {
            esp_websocket_client_destroy(ws_to_stop);
        } else {
            ESP_LOGE(TAG, "WSS 任务 %s 停止超时未退出，跳过 destroy 以防释放后使用", task_name_copy);
        }
    }
    net_tx_lock();
    if (atomic_load(&s_ws_active_gen) == 0u) {
        atomic_store(&s_ws_task_handle, 0u);
        atomic_store(&s_ws_needs_reap, false);
        atomic_store(&s_ws_last_err_http, 0);
        atomic_store(&s_ws_last_err_handshake, false);
        atomic_store(&s_ws_connected_since_ms, 0u);
        atomic_store(&s_ws_disconnected_ms, 0u);
        atomic_store(&s_ws_connected_evt_pending, false);
    }
    net_tx_unlock();
    botbod_ws_reasm_reset(&s_ws_reasm);
    if (s_bbp_ctx) {
        bbp_client_set_online(s_bbp_ctx, false);
    }
    ws_lifecycle_unlock();
}

static void stop_ws_safe(void) {
    stop_ws_safe_ex(false);
}

static bool is_provisioned_impl(void) {
    char tok[128] = "";
    return botbod_net_nvs_get_str(BOTBOD_NVS_ACCESS_TOK, tok, sizeof(tok)) && tok[0] != '\0';
}

static bool clear_pairing_impl(void) {
    nvs_erase_key_impl(BOTBOD_NVS_ACCESS_TOK);
    nvs_erase_key_impl(BOTBOD_NVS_REFRESH_TOK);
    nvs_erase_key_impl(BOTBOD_NVS_TOKEN_TTL);
    s_token_expires_at_ms = 0;
    atomic_fetch_add(&s_token_epoch, 1u);
    atomic_store(&s_force_token_refresh, false);
    atomic_store(&s_ws_consec_errors, 0);
    atomic_store(&s_ws_auth_stopped, false);
    atomic_store(&s_retry_reset_cleared, true);
    stop_ws_safe();
    return true;
}

static bool set_token_pair_impl(const char *access_token, const char *refresh_token,
                                int64_t expires_in_s) {
    bool ok1 = botbod_net_nvs_set_str(BOTBOD_NVS_ACCESS_TOK, access_token);
    bool ok2 = ok1 && botbod_net_nvs_set_str(BOTBOD_NVS_REFRESH_TOK, refresh_token);
    if (ok1 && !ok2) {
        (void)nvs_erase_key_impl(BOTBOD_NVS_ACCESS_TOK);
    }
    if (ok1 && ok2) {
        const int64_t k_max_ttl_s = 86400LL * 365LL;
        int64_t ttl_s = (expires_in_s >= 120LL)
                            ? (expires_in_s > k_max_ttl_s ? k_max_ttl_s : expires_in_s)
                            : 3600LL;
        uint64_t t_now = now_ms();
        botbod_net_nvs_set_int(BOTBOD_NVS_TOKEN_TTL, (int)ttl_s);
        s_token_expires_at_ms = (int64_t)(t_now + (uint64_t)ttl_s * 1000ULL);
        atomic_store(&s_token_pair_updated_ms, (uint_fast64_t)t_now);
        atomic_store(&s_token_pair_updated_ttl_s, (int_fast64_t)ttl_s);
        atomic_fetch_add(&s_token_epoch, 1u);
        atomic_store(&s_ws_auth_stopped, false);
        atomic_store(&s_retry_reset_cleared, false);
        atomic_store(&s_retry_reset_token, true);
        atomic_store(&s_activate_reset_backoff, true);
        atomic_store(&s_force_token_refresh, false);
        atomic_store(&s_ws_consec_errors, 0);
    }
    return ok1 && ok2;
}

static void net_copy_cstr(char *dst, size_t cap, const char *src) {
    (void)botbod_utf8_copy(dst, cap, src);
}

static void apply_wifi_impl(const char *ssid, const char *pass) {
    wifi_config_t wcfg;
    memset(&wcfg, 0, sizeof(wcfg));
    net_copy_cstr((char *)wcfg.sta.ssid, sizeof(wcfg.sta.ssid), ssid);
    if (pass) {
        net_copy_cstr((char *)wcfg.sta.password, sizeof(wcfg.sta.password), pass);
    }
    wcfg.sta.threshold.authmode = (pass && pass[0]) ? WIFI_AUTH_WPA2_PSK : WIFI_AUTH_OPEN;
    /* 多节点 Mesh 环境强制全信道扫描并优先锁定信号最强的主路由，避免粘在 -83 dBm 弱信号副节点 */
    wcfg.sta.scan_method = WIFI_ALL_CHANNEL_SCAN;
    wcfg.sta.sort_method = WIFI_CONNECT_AP_BY_SIGNAL;
    esp_wifi_disconnect();
    esp_wifi_set_config(WIFI_IF_STA, &wcfg);
    esp_wifi_connect();
    ESP_LOGI(TAG, "开始连接 Wi-Fi: %s", ssid);
}

static bool wifi_is_connected_impl(void) {
    return atomic_load(&s_wifi_connected);
}

static bool ws_is_connected_impl(void) {
    return atomic_load(&s_ws_connected);
}

static const char *node_id_impl(void) {
    return s_node_id;
}

static bool on_device_id_set_impl(const char *device_id) {
    if (!botbod_validate_device_id(device_id)) {
        return false;
    }
    net_tx_lock();
    snprintf(s_node_id, sizeof(s_node_id), "%s", device_id);
    net_tx_unlock();
    atomic_fetch_add(&s_token_epoch, 1u);
    atomic_store(&s_ws_auth_stopped, false);
    atomic_store(&s_activate_reset_backoff, true);
    atomic_store(&s_retry_reset_cleared, true);
    stop_ws_safe();
    ESP_LOGI(TAG, "已更新绑定设备标识 node_id=%s", s_node_id);
    return true;
}

static const char *fw_version_impl(void) {
    return s_fw_version;
}

static const char *board_id_impl(void) {
    return botbod_board_info()->board_id;
}

typedef struct {
    char buf[1024];
    size_t len;
    bool headers_complete;
    int status_code;
} http_resp_acc_t;

static esp_err_t mint_http_event_cb(esp_http_client_event_t *evt) {
    http_resp_acc_t *acc = (http_resp_acc_t *)evt->user_data;
    if (!acc) {
        return ESP_OK;
    }
    if (evt->event_id == HTTP_EVENT_ON_HEADERS_COMPLETE) {
        acc->headers_complete = true;
        if (evt->client) {
            acc->status_code = esp_http_client_get_status_code(evt->client);
        }
    } else if (evt->event_id == HTTP_EVENT_ON_DATA && evt->data && evt->data_len > 0) {
        size_t space = sizeof(acc->buf) - 1u - acc->len;
        size_t copy_n = (size_t)evt->data_len < space ? (size_t)evt->data_len : space;
        if (copy_n > 0) {
            memcpy(acc->buf + acc->len, evt->data, copy_n);
            acc->len += copy_n;
            acc->buf[acc->len] = '\0';
        }
    }
    return ESP_OK;
}

/* 统一受控 HTTP 令牌请求（严格禁用自动重定向与内置 Basic/Digest 重试，杜绝认证头泄露与 401 状态码吞没） */
static int post_token_endpoint(const char *hub_url, const char *path,
                               const char *bearer_token, const char *json_body,
                               char *out_access, size_t access_cap,
                               char *out_refresh, size_t refresh_cap,
                               int64_t *out_expires_in_s) {
    char endpoint[320];
    snprintf(endpoint, sizeof(endpoint), "%s%s", hub_url, path);

    char auth_hdr[300];
    snprintf(auth_hdr, sizeof(auth_hdr), "Bearer %s", bearer_token);

    http_resp_acc_t *acc = heap_caps_calloc(1, sizeof(http_resp_acc_t),
                                            MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    if (!acc) {
        acc = calloc(1, sizeof(http_resp_acc_t));
    }
    if (!acc) {
        return -1;
    }

    esp_http_client_config_t hcfg = {
        .url = endpoint,
        .method = HTTP_METHOD_POST,
        .timeout_ms = 10000,
        .disable_auto_redirect = true,
        .max_authorization_retries = -1, /* ESP-IDF 6.x 中 -1 映射为 0，禁用 Bearer 端点的 Basic/Digest 自动重试 */
        .event_handler = mint_http_event_cb,
        .user_data = acc,
        .crt_bundle_attach = esp_crt_bundle_attach,
    };
    esp_http_client_handle_t client = esp_http_client_init(&hcfg);
    if (!client) {
        net_wipe_mem(auth_hdr, sizeof(auth_hdr));
        free(acc);
        return -1;
    }
    esp_http_client_set_header(client, "Authorization", auth_hdr);
    esp_http_client_set_header(client, "Content-Type", "application/json");
    esp_http_client_set_post_field(client, json_body, (int)strlen(json_body));

    esp_err_t err = esp_http_client_perform(client);
    int raw_status = esp_http_client_get_status_code(client);
    if (raw_status <= 0 && acc->status_code > 0) {
        raw_status = acc->status_code;
    }
    int status = botbod_http_resolve_status(err == ESP_OK, acc->headers_complete, raw_status);
    esp_http_client_cleanup(client);
    if (err != ESP_OK) {
        ESP_LOGW(TAG, "HTTP 令牌请求异常 (path=%s, err=%s, raw=%d, hdr=%d, status=%d)",
                 path, esp_err_to_name(err), raw_status, acc->headers_complete ? 1 : 0, status);
    }

    if (err == ESP_OK && status == 200 && acc->len > 0) {
        cJSON *root = cJSON_Parse(acc->buf);
        if (root) {
            const cJSON *at = cJSON_GetObjectItemCaseSensitive(root, "access_token");
            const cJSON *rt = cJSON_GetObjectItemCaseSensitive(root, "refresh_token");
            const cJSON *exp = cJSON_GetObjectItemCaseSensitive(root, "expires_in");
            if (cJSON_IsString(at) && at->valuestring &&
                cJSON_IsString(rt) && rt->valuestring) {
                net_copy_cstr(out_access, access_cap, at->valuestring);
                net_copy_cstr(out_refresh, refresh_cap, rt->valuestring);
                if (out_expires_in_s && cJSON_IsNumber(exp)) {
                    *out_expires_in_s = (int64_t)exp->valuedouble;
                }
            }
            cJSON_Delete(root);
        }
    }
    net_wipe_mem(auth_hdr, sizeof(auth_hdr));
    net_wipe_mem(acc, sizeof(*acc));
    free(acc);
    return status;
}

static int mint_device_token_impl(const char *hub_url, const char *sdk_token,
                                  const char *device_id,
                                  char *out_access, size_t access_cap,
                                  char *out_refresh, size_t refresh_cap,
                                  int64_t *out_expires_in_s) {
    char body[320];
    snprintf(body, sizeof(body),
             "{\"device_id\":\"%s\",\"model_id\":\"%s\",\"firmware_version\":\"%s\"}",
             device_id, botbod_board_info()->board_id, s_fw_version);
    int status = post_token_endpoint(hub_url, "/device_token/mint", sdk_token, body,
                                     out_access, access_cap, out_refresh, refresh_cap,
                                     out_expires_in_s);
    unsigned tok_len = 0;
    char fp[9] = "";
    botbod_token_fingerprint(sdk_token, &tok_len, fp);
    ESP_LOGI(TAG, "自激活 /device_token/mint 状态=%d (device_id=%s, token_len=%u, fp=%s)",
             status, device_id, tok_len, fp);
    return status;
}

static void maybe_refresh_expiring_tokens(botbod_net_retry_t *retry) {
    if (!retry || !atomic_load(&s_wifi_connected) || !is_provisioned_impl()) {
        return;
    }
    uint64_t t_now = now_ms();
    bool forced = false;
    bool auth_rejected = false;
    if (!botbod_net_retry_should_refresh(retry, t_now, &forced, &auth_rejected)) {
        return;
    }
    atomic_store(&s_force_token_refresh, false);

    char hub_url[BOTBOD_HUB_URL_MAX] = "";
    char refresh_tok[256] = "";
    bool has_hub = botbod_net_nvs_get_str(BOTBOD_NVS_HUB_URL, hub_url, sizeof(hub_url)) &&
                   hub_url[0] != '\0';
    bool has_ref = botbod_net_nvs_get_str(BOTBOD_NVS_REFRESH_TOK, refresh_tok, sizeof(refresh_tok)) &&
                   refresh_tok[0] != '\0';
    bool missing_refresh = (!has_hub || !has_ref);

    char new_acc[256] = "";
    char new_ref[256] = "";
    int64_t exp_s = 3600;
    int status = -1;
    uint32_t epoch0 = (uint32_t)atomic_load(&s_token_epoch);
    if (!missing_refresh) {
        char body[256];
        snprintf(body, sizeof(body), "{\"device_id\":\"%s\"}", s_node_id);
        status = post_token_endpoint(hub_url, "/device_token/refresh", refresh_tok, body,
                                     new_acc, sizeof(new_acc), new_ref, sizeof(new_ref), &exp_s);
    }
    net_wipe_mem(refresh_tok, sizeof(refresh_tok));

    if ((uint32_t)atomic_load(&s_token_epoch) != epoch0) {
        /* 阻塞刷新期间用户或其他线程已更新/清空凭据，丢弃陈旧响应防止覆盖或误删新令牌 */
        net_wipe_mem(new_acc, sizeof(new_acc));
        net_wipe_mem(new_ref, sizeof(new_ref));
        ESP_LOGI(TAG, "刷新请求在途期间凭据已变更，忽略过期响应 (status=%d)", status);
        return;
    }

    uint64_t t_after = now_ms();
    bool valid_pair = (new_acc[0] != '\0' && new_ref[0] != '\0');
    uint8_t prev_ref_idx = retry->refresh_backoff_idx;
    uint64_t prev_exp_ms = retry->token_expires_ms;
    botbod_refresh_action_t act = botbod_net_retry_on_refresh_result(
        retry, t_after, status, valid_pair, exp_s, missing_refresh, auth_rejected);
    if (act == BOTBOD_REFRESH_ACT_UPDATED) {
        if (set_token_pair_impl(new_acc, new_ref, exp_s)) {
            stop_ws_safe();
            ESP_LOGI(TAG, "访问令牌已自动轮转刷新 (forced=%d)，准备重连 BBP-Lite", forced ? 1 : 0);
        } else {
            retry->refresh_backoff_idx = prev_ref_idx;
            retry->token_expires_ms = prev_exp_ms;
            (void)botbod_net_retry_on_refresh_result(
                retry, now_ms(), -1, false, 0, false, auth_rejected);
            ESP_LOGE(TAG, "新令牌写入 NVS 失败，将按退避策略稍后重试");
        }
    } else if (act == BOTBOD_REFRESH_ACT_CLEAR_AUTH) {
        if (missing_refresh) {
            ESP_LOGW(TAG, "访问令牌已失效且缺少刷新令牌，清空令牌对并停止自动重连");
        } else {
            ESP_LOGW(TAG, "刷新令牌失效 (%d)，清空令牌对回退重新自激活并停止重连", status);
        }
        clear_pairing_impl();
        bool still_prov = is_provisioned_impl();
        atomic_store(&s_ws_auth_stopped, still_prov);
        atomic_store(&s_retry_reset_cleared, false);
        botbod_net_retry_on_pairing_cleared(retry, still_prov);
    } else if (act == BOTBOD_REFRESH_ACT_RETRY_BACKOFF) {
        uint64_t delay_s = (retry->refresh_next_ms > t_after)
                               ? ((retry->refresh_next_ms - t_after + 999ULL) / 1000ULL)
                               : 0ULL;
        ESP_LOGW(TAG, "刷新令牌暂未成功 (status=%d, forced=%d, missing=%d)，%llu 秒后重试",
                 status, forced ? 1 : 0, missing_refresh ? 1 : 0, (unsigned long long)delay_s);
    }
    net_wipe_mem(new_acc, sizeof(new_acc));
    net_wipe_mem(new_ref, sizeof(new_ref));
    s_token_expires_at_ms = (int64_t)retry->token_expires_ms;
}

static void delayed_restart_cb(void *arg) {
    (void)arg;
    esp_restart();
}

static void request_restart_impl(void) {
    /* 异步延迟 250ms 重启，确保串口 @reboot ok 完整发送给上位机后再复位 */
    if (!s_restart_timer) {
        const esp_timer_create_args_t targs = {
            .callback = delayed_restart_cb,
            .arg = NULL,
            .dispatch_method = ESP_TIMER_TASK,
            .name = "bb_reboot",
        };
        if (esp_timer_create(&targs, &s_restart_timer) != ESP_OK) {
            s_restart_timer = NULL;
        }
    }
    if (s_restart_timer) {
        esp_timer_stop(s_restart_timer);
        if (esp_timer_start_once(s_restart_timer, 250000ULL) == ESP_OK) {
            return;
        }
    }
    vTaskDelay(pdMS_TO_TICKS(250));
    esp_restart();
}

static void kick_activate_impl(void) {
    if (s_act_sem) {
        xSemaphoreGive(s_act_sem);
    }
}

static void kick_prov_activate_impl(void) {
    /* 配网或串口显式更新凭据时解除鉴权停手与激活退避，立即尝试重新激活 */
    atomic_fetch_add(&s_token_epoch, 1u);
    atomic_store(&s_ws_auth_stopped, false);
    atomic_store(&s_activate_reset_backoff, true);
    kick_activate_impl();
}

static void wake_device_impl(void) {
    botbod_app_poke_activity();
}

/* 串口配置指令由 botbod_prov_core 统一落盘 NVS，此处回调仅实时生效硬件状态并同步 UI，彻底消除 NVS 双倍擦写 */
static void on_brightness_set_impl(int pct) {
    botbod_board_set_brightness(pct);
    botbod_ui_menu_sync_settings();
}

static int on_brightness_get_impl(void) {
    return botbod_board_get_brightness();
}

static void on_sleep_set_impl(int sec) {
    botbod_app_set_sleep_sec(sec);
    botbod_app_poke_activity();
    botbod_ui_menu_sync_settings();
}

static int on_sleep_get_impl(void) {
    return botbod_app_get_sleep_sec();
}

static void on_volume_set_impl(int pct) {
    botbod_board_set_volume(pct);
    botbod_ui_menu_sync_settings();
}

static int on_volume_get_impl(void) {
    return botbod_board_get_volume();
}

static void on_speaker_set_impl(bool enabled) {
    botbod_board_set_speaker_enabled(enabled);
    botbod_ui_menu_sync_settings();
}

static bool on_speaker_get_impl(void) {
    return botbod_board_get_speaker_enabled();
}

static void on_mic_gain_set_impl(int db) {
    botbod_board_set_mic_gain(db);
    botbod_ui_menu_sync_settings();
}

static int on_mic_gain_get_impl(void) {
    return botbod_board_get_mic_gain();
}

static bool on_avatar_pack_set_impl(const char *pack_id) {
    if (!botbod_avatar_set_pack(pack_id)) {
        return false;
    }
    botbod_ui_menu_sync_settings();
    return true;
}

static const char *on_avatar_pack_get_impl(void) {
    return botbod_avatar_get_pack();
}

static bool on_avatar_hd_ready_impl(void) {
    return botbod_avatar_is_hd_ready();
}

static void on_avatar_approval_set_impl(bool active) {
    botbod_avatar_set_approval(active);
}

static void on_dnd_set_impl(bool enabled) {
    botbod_app_set_dnd(enabled);
    botbod_ui_menu_sync_settings();
}

static bool on_dnd_get_impl(void) {
    return botbod_app_get_dnd();
}

static bool on_lang_set_impl(const char *lang) {
    if (!botbod_app_set_lang(lang)) {
        return false;
    }
    botbod_ui_menu_sync_settings();
    botbod_net_report_lang(botbod_i18n_get_bcp47(botbod_i18n_get_lang()));
    return true;
}

static const char *on_lang_get_impl(void) {
    return botbod_app_get_lang();
}

static const char *on_outfit_id_get_impl(void) {
    return botbod_wardrobe_get_outfit_id();
}

static void on_mic_mute_set_impl(bool muted) {
    botbod_app_set_mic_muted(muted);
    botbod_ui_menu_sync_settings();
}

static bool on_mic_mute_get_impl(void) {
    return botbod_app_get_mic_muted();
}

static const botbod_prov_ops_t k_esp32_prov_ops = {
    .nvs_get_str = botbod_net_nvs_get_str,
    .nvs_set_str = botbod_net_nvs_set_str,
    .nvs_erase_key = nvs_erase_key_impl,
    .is_provisioned = is_provisioned_impl,
    .clear_pairing = clear_pairing_impl,
    .set_token_pair = set_token_pair_impl,
    .apply_wifi = apply_wifi_impl,
    .wifi_is_connected = wifi_is_connected_impl,
    .ws_is_connected = ws_is_connected_impl,
    .node_id = node_id_impl,
    .on_device_id_set = on_device_id_set_impl,
    .firmware_version = fw_version_impl,
    .board_id = board_id_impl,
    .mint_device_token = mint_device_token_impl,
    .request_restart = request_restart_impl,
    .kick_activate = kick_prov_activate_impl,
    .wake_device = wake_device_impl,
    .on_brightness_set = on_brightness_set_impl,
    .on_brightness_get = on_brightness_get_impl,
    .on_sleep_set = on_sleep_set_impl,
    .on_sleep_get = on_sleep_get_impl,
    .on_volume_set = on_volume_set_impl,
    .on_volume_get = on_volume_get_impl,
    .on_speaker_set = on_speaker_set_impl,
    .on_speaker_get = on_speaker_get_impl,
    .on_mic_gain_set = on_mic_gain_set_impl,
    .on_mic_gain_get = on_mic_gain_get_impl,
    .on_avatar_pack_set = on_avatar_pack_set_impl,
    .on_avatar_pack_get = on_avatar_pack_get_impl,
    .on_avatar_hd_ready = on_avatar_hd_ready_impl,
    .on_avatar_approval_set = on_avatar_approval_set_impl,
    .on_dnd_set = on_dnd_set_impl,
    .on_dnd_get = on_dnd_get_impl,
    .on_lang_set = on_lang_set_impl,
    .on_lang_get = on_lang_get_impl,
    .discover_hub_mdns = botbod_softap_discover_hub_mdns,
    .start_softap_portal = botbod_softap_portal_start,
    .stop_softap_portal = botbod_softap_portal_stop,
    .is_softap_active = botbod_softap_portal_is_active,
    .on_outfit_id_get = on_outfit_id_get_impl,
    .on_mic_mute_set = on_mic_mute_set_impl,
    .on_mic_mute_get = on_mic_mute_get_impl,
};

void botbod_net_report_lang(const char *bcp47_lang) {
    const char *lang_code = (bcp47_lang && bcp47_lang[0] != '\0')
                                ? bcp47_lang
                                : botbod_i18n_get_bcp47(botbod_i18n_get_lang());
    ws_detached_tx_t tx = {0};
    net_tx_lock();
    if (s_ws && atomic_load(&s_ws_connected) && s_bbp_ctx && s_json_scratch) {
        uint64_t seq = 0;
        bbp_client_alloc_seq(s_bbp_ctx, &seq);
        int n = snprintf(
            s_json_scratch, 8192u,
            "{\"version\":\"1.0\",\"type\":\"ui.state\",\"id\":\"lg-%llu\","
            "\"ts\":%llu,\"seq\":%llu,"
            "\"payload\":{\"widget_id\":\"sys.lang\",\"state\":\"interacted\",\"lang\":\"%s\"}}",
            (unsigned long long)seq,
            (unsigned long long)now_ms(),
            (unsigned long long)seq,
            lang_code);
        if (n > 0 && (size_t)n < 8192u) {
            ws_tx_prepare_text_locked(&tx, s_json_scratch, (size_t)n);
        }
    }
    net_tx_unlock();
    ws_tx_commit_text(&tx, BOTBOD_WS_SEND_TEXT_TIMEOUT_MS);
    ESP_LOGI(TAG, "已向中枢同步设备语言: lang=%s", lang_code);
}

static void send_device_manifest(void) {
    char active_bot_id[BOTBOD_BOT_ID_MAX + 1] = "";
    /* 在发送短锁之外读取 NVS，避免持锁访问 Flash；仅当明确持久化过用户选定 Bot 时才随清单上报 */
    bool has_persisted_bot =
        botbod_net_nvs_get_str("bb_active_bot", active_bot_id, sizeof(active_bot_id)) &&
        active_bot_id[0] != '\0';
    botbod_lang_t cur_lang = botbod_i18n_get_lang();
    const char *cur_bcp47 = botbod_i18n_get_bcp47(cur_lang);
    bool is_en = (cur_lang == BOTBOD_LANG_EN);

    ws_detached_tx_t tx = {0};
    net_tx_lock();
    if (s_tx_env && s_bbp_ctx && s_json_scratch) {
        uint64_t seq = 0;
        bbp_client_alloc_seq(s_bbp_ctx, &seq);
        bbp_envelope_init(s_tx_env, BBP_MSG_DEVICE_MANIFEST);
        snprintf(s_tx_env->id, sizeof(s_tx_env->id), "mf-%llu", (unsigned long long)seq);
        s_tx_env->ts = now_ms();
        s_tx_env->seq = seq;

        bbp_device_manifest_t *m = &s_tx_env->payload.device_manifest;
        net_copy_cstr(m->node_id, sizeof(m->node_id), s_node_id);
        net_copy_cstr(m->model_id, sizeof(m->model_id), botbod_board_info()->board_id);
        net_copy_cstr(m->display_name, sizeof(m->display_name),
                      is_en ? "BotBod Waveshare 1.75C Round" : "BotBod 微雪 1.75C 圆屏终端");
        net_copy_cstr(m->firmware_version, sizeof(m->firmware_version), s_fw_version);
        if (has_persisted_bot) {
            m->has_active_bot_id = true;
            net_copy_cstr(m->active_bot_id, sizeof(m->active_bot_id), active_bot_id);
        } else {
            m->has_active_bot_id = false;
        }

        m->audio.codecs[0] = BBP_CODEC_PCM16LE;
        m->audio.codec_count = 1u;
        m->audio.sample_rates[0] = 16000u;
        m->audio.sample_rate_count = 1u;
        m->audio.frame_ms = 20u;

        m->has_screen = true;
        m->screen.has_screen = true;
        m->screen.has_shape = true;
        m->screen.shape = BBP_SCREEN_ROUND;
        m->screen.has_width = true;
        m->screen.width = botbod_board_info()->screen_w;
        m->screen.has_height = true;
        m->screen.height = botbod_board_info()->screen_h;
        m->screen.has_touch = true;
        m->screen.touch = true;

        m->capabilities.buttons = true;
        /* 仅当板载六轴 IMU 实际初始化就绪时声明传感器能力，不以设置项冒充传感器 */
        bool imu_ready = botbod_imu_is_ready();
        m->capabilities.sensors = imu_ready;
        m->capabilities.camera = false;
        /* 诚实申报：当前未启用本地离线落盘缓存队列 */
        m->capabilities.offline_queue = false;

        m->has_guide = true;
        net_copy_cstr(m->guide, sizeof(m->guide),
                      is_en ? "BotBod ESP32-S3 Waveshare 1.75C Native Terminal (BBP-Lite/1.0)"
                            : "BotBod 纯自主 ESP32-S3 微雪 1.75C 原生终端（BBP-Lite/1.0）");

        /* 先经标准 libbbp_lite 编码，再在 payload 附加标准 BCP-47 lang、真实传感器清单与审批回执能力 */
        size_t out_len = 0u;
        if (bbp_envelope_encode(s_tx_env, s_json_scratch, 8192u, &out_len) == BBP_OK) {
            bool prepared_enriched = false;
            cJSON *root = cJSON_ParseWithLength(s_json_scratch, out_len);
            if (root) {
                cJSON *pl = cJSON_GetObjectItemCaseSensitive(root, "payload");
                if (cJSON_IsObject(pl)) {
                    cJSON_AddStringToObject(pl, "lang", cur_bcp47);
                    cJSON *sensors_arr = cJSON_AddArrayToObject(pl, "sensors");
                    if (sensors_arr && imu_ready) {
                        cJSON_AddItemToArray(sensors_arr, cJSON_CreateString("imu_accel_z"));
                        cJSON_AddItemToArray(sensors_arr, cJSON_CreateString("imu_flip_count"));
                    }
                    cJSON *caps = cJSON_GetObjectItemCaseSensitive(pl, "capabilities");
                    if (cJSON_IsObject(caps)) {
                        cJSON_AddBoolToObject(caps, "approval_ack", true);
                        cJSON_AddBoolToObject(caps, "audio_played_ack", true);
                        cJSON_AddBoolToObject(caps, "voice_session", true);
                    }
                    if (cJSON_PrintPreallocated(root, s_json_scratch, 8192, false)) {
                        ws_tx_prepare_text_locked(&tx, s_json_scratch, strlen(s_json_scratch));
                        prepared_enriched = true;
                    }
                }
                cJSON_Delete(root);
            }
            if (!prepared_enriched) {
                ws_tx_prepare_text_locked(&tx, s_json_scratch, out_len);
            }
        }
    }
    net_tx_unlock();
    ws_tx_commit_text(&tx, BOTBOD_WS_SEND_TEXT_TIMEOUT_MS);
    ESP_LOGI(TAG, "已发送 BBP-Lite/1.0 device.manifest (node=%s, bot=%s, lang=%s)",
             s_node_id, active_bot_id, cur_bcp47);
}

/* 向中枢发送 BBP-Lite/1.0 扩展原语 bot.list 请求，实时同步用户真实启用的智能体清单 */
static void send_bot_list_request(void) {
    ws_detached_tx_t tx = {0};
    net_tx_lock();
    if (s_ws && atomic_load(&s_ws_connected) && s_bbp_ctx && s_json_scratch) {
        uint64_t seq = 0;
        bbp_client_alloc_seq(s_bbp_ctx, &seq);
        int n = snprintf(
            s_json_scratch, 8192u,
            "{\"version\":\"1.0\",\"type\":\"bot.list\",\"id\":\"bl-%llu\","
            "\"ts\":%llu,\"seq\":%llu,\"payload\":{\"direction\":\"request\"}}",
            (unsigned long long)seq,
            (unsigned long long)now_ms(),
            (unsigned long long)seq);
        if (n > 0 && (size_t)n < 8192u) {
            ws_tx_prepare_text_locked(&tx, s_json_scratch, (size_t)n);
        }
    }
    net_tx_unlock();
    ws_tx_commit_text(&tx, BOTBOD_WS_SEND_TEXT_TIMEOUT_MS);
}

static void send_wardrobe_catalog_request(void) {
    ws_detached_tx_t tx = {0};
    net_tx_lock();
    if (s_ws && atomic_load(&s_ws_connected) && s_bbp_ctx && s_json_scratch) {
        uint64_t seq = 0;
        bbp_client_alloc_seq(s_bbp_ctx, &seq);
        int n = snprintf(
            s_json_scratch, 8192u,
            "{\"version\":\"1.0\",\"type\":\"wardrobe.event\",\"id\":\"wc-%llu\","
            "\"ts\":%llu,\"seq\":%llu,"
            "\"payload\":{\"action\":\"catalog_req\",\"outfit_id\":\"%s\",\"lang\":\"%s\"}}",
            (unsigned long long)seq,
            (unsigned long long)now_ms(),
            (unsigned long long)seq,
            botbod_wardrobe_get_outfit_id(),
            botbod_i18n_get_bcp47(botbod_i18n_get_lang()));
        if (n > 0 && (size_t)n < 8192u) {
            ws_tx_prepare_text_locked(&tx, s_json_scratch, (size_t)n);
        }
    }
    net_tx_unlock();
    ws_tx_commit_text(&tx, BOTBOD_WS_SEND_TEXT_TIMEOUT_MS);
}

void botbod_net_notify_outfit_install_done(const char *outfit_id, bool ok,
                                           const char *current_outfit_id,
                                           const char *pack_id, uint32_t elapsed_ms,
                                           const char *err_msg) {
    ws_detached_tx_t tx = {0};
    net_tx_lock();
    if (s_ws && atomic_load(&s_ws_connected) && s_bbp_ctx && s_json_scratch) {
        uint64_t seq = 0;
        bbp_client_alloc_seq(s_bbp_ctx, &seq);
        cJSON *root = cJSON_CreateObject();
        if (root) {
            cJSON_AddStringToObject(root, "version", "1.0");
            cJSON_AddStringToObject(root, "type", "wardrobe.event");
            char idbuf[32];
            snprintf(idbuf, sizeof(idbuf), "wd-%llu", (unsigned long long)seq);
            cJSON_AddStringToObject(root, "id", idbuf);
            cJSON_AddNumberToObject(root, "ts", (double)now_ms());
            cJSON_AddNumberToObject(root, "seq", (double)seq);
            cJSON *pl = cJSON_AddObjectToObject(root, "payload");
            if (pl) {
                cJSON_AddStringToObject(pl, "action", "install_done");
                cJSON_AddStringToObject(pl, "outfit_id", outfit_id ? outfit_id : "");
                cJSON_AddStringToObject(pl, "current_outfit_id",
                                        (current_outfit_id && current_outfit_id[0])
                                            ? current_outfit_id
                                            : botbod_wardrobe_get_outfit_id());
                cJSON_AddBoolToObject(pl, "ok", ok);
                cJSON_AddStringToObject(pl, "pack_id", pack_id ? pack_id : "");
                cJSON_AddNumberToObject(pl, "elapsed_ms", (double)elapsed_ms);
                cJSON_AddStringToObject(pl, "lang", botbod_i18n_get_bcp47(botbod_i18n_get_lang()));
                if (err_msg && err_msg[0]) {
                    cJSON_AddStringToObject(pl, "error", err_msg);
                }
            }
            if (cJSON_PrintPreallocated(root, s_json_scratch, 8192, false)) {
                ws_tx_prepare_text_locked(&tx, s_json_scratch, strlen(s_json_scratch));
            }
            cJSON_Delete(root);
        }
    }
    net_tx_unlock();
    ws_tx_commit_text(&tx, BOTBOD_WS_SEND_TEXT_TIMEOUT_MS);
}

void botbod_net_request_outfit_select(const char *outfit_id) {
    if (!outfit_id || !outfit_id[0]) return;
    ws_detached_tx_t tx = {0};
    net_tx_lock();
    if (s_ws && atomic_load(&s_ws_connected) && s_bbp_ctx && s_json_scratch) {
        uint64_t seq = 0;
        bbp_client_alloc_seq(s_bbp_ctx, &seq);
        int n = snprintf(
            s_json_scratch, 8192u,
            "{\"version\":\"1.0\",\"type\":\"wardrobe.event\",\"id\":\"ws-%llu\","
            "\"ts\":%llu,\"seq\":%llu,"
            "\"payload\":{\"action\":\"select_outfit\",\"outfit_id\":\"%s\",\"lang\":\"%s\"}}",
            (unsigned long long)seq,
            (unsigned long long)now_ms(),
            (unsigned long long)seq,
            outfit_id,
            botbod_i18n_get_bcp47(botbod_i18n_get_lang()));
        if (n > 0 && (size_t)n < 8192u) {
            ws_tx_prepare_text_locked(&tx, s_json_scratch, (size_t)n);
        }
    }
    net_tx_unlock();
    ws_tx_commit_text(&tx, BOTBOD_WS_SEND_TEXT_TIMEOUT_MS);
}

void botbod_net_request_wardrobe_auto(bool enabled) {
    ws_detached_tx_t tx = {0};
    net_tx_lock();
    if (s_ws && atomic_load(&s_ws_connected) && s_bbp_ctx && s_json_scratch) {
        uint64_t seq = 0;
        bbp_client_alloc_seq(s_bbp_ctx, &seq);
        int n = snprintf(
            s_json_scratch, 8192u,
            "{\"version\":\"1.0\",\"type\":\"wardrobe.event\",\"id\":\"wa-%llu\","
            "\"ts\":%llu,\"seq\":%llu,\"payload\":{\"action\":\"set_auto\",\"auto_enabled\":%s}}",
            (unsigned long long)seq,
            (unsigned long long)now_ms(),
            (unsigned long long)seq,
            enabled ? "true" : "false");
        if (n > 0 && (size_t)n < 8192u) {
            ws_tx_prepare_text_locked(&tx, s_json_scratch, (size_t)n);
        }
    }
    net_tx_unlock();
    ws_tx_commit_text(&tx, BOTBOD_WS_SEND_TEXT_TIMEOUT_MS);
}

void botbod_net_request_wardrobe_effect(const char *effect_slug) {
    if (!effect_slug || !effect_slug[0]) return;
    ws_detached_tx_t tx = {0};
    net_tx_lock();
    if (s_ws && atomic_load(&s_ws_connected) && s_bbp_ctx && s_json_scratch) {
        uint64_t seq = 0;
        bbp_client_alloc_seq(s_bbp_ctx, &seq);
        int n = snprintf(
            s_json_scratch, 8192u,
            "{\"version\":\"1.0\",\"type\":\"wardrobe.event\",\"id\":\"wf-%llu\","
            "\"ts\":%llu,\"seq\":%llu,\"payload\":{\"action\":\"set_effect\",\"effect\":\"%s\"}}",
            (unsigned long long)seq,
            (unsigned long long)now_ms(),
            (unsigned long long)seq,
            effect_slug);
        if (n > 0 && (size_t)n < 8192u) {
            ws_tx_prepare_text_locked(&tx, s_json_scratch, (size_t)n);
        }
    }
    net_tx_unlock();
    ws_tx_commit_text(&tx, BOTBOD_WS_SEND_TEXT_TIMEOUT_MS);
}

static void send_approval_decision_enum(const botbod_ui_approval_item_t *item,
                                        bbp_approval_decision_t decision,
                                        int option_idx,
                                        bool timed_out,
                                        bool from_touch) {
    if (!item) {
        return;
    }
    ws_detached_tx_t tx = {0};
    net_tx_lock();
    if (s_tx_env && s_bbp_ctx && s_ws && atomic_load(&s_ws_connected) && s_json_scratch) {
        uint64_t seq = 0;
        bbp_client_alloc_seq(s_bbp_ctx, &seq);
        bbp_envelope_init(s_tx_env, BBP_MSG_APPROVAL_DECISION);
        snprintf(s_tx_env->id, sizeof(s_tx_env->id), "ap-%llu", (unsigned long long)seq);
        s_tx_env->ts = now_ms();
        s_tx_env->seq = seq;

        bbp_approval_decision_t_msg *d = &s_tx_env->payload.approval_decision;
        net_copy_cstr(d->approval_id, sizeof(d->approval_id), item->approval_id);
        net_copy_cstr(d->interaction_id, sizeof(d->interaction_id), item->interaction_id);
        net_copy_cstr(d->nonce_token, sizeof(d->nonce_token), item->nonce_token);
        d->decision = timed_out ? BBP_DECISION_TIMEOUT : decision;
        d->source = timed_out
                        ? BBP_SOURCE_TIMEOUT_FAIL_CLOSED
                        : (from_touch ? BBP_SOURCE_TOUCH_SCREEN : BBP_SOURCE_PHYSICAL_BUTTON);
        d->decided_at_ms = now_ms();

        /* 优先经标准 libbbp_lite 编码器校验输出；仅远端下发多选项且非超时裁决时附带选项索引与标签 */
        size_t out_len = 0u;
        if (bbp_envelope_encode(s_tx_env, s_json_scratch, 8192u, &out_len) == BBP_OK) {
            bool prepared_enriched = false;
            if (item->has_remote_options && !timed_out && option_idx >= 0 &&
                (size_t)option_idx < item->option_count) {
                cJSON *root = cJSON_ParseWithLength(s_json_scratch, out_len);
                if (root) {
                    cJSON *pl = cJSON_GetObjectItemCaseSensitive(root, "payload");
                    if (cJSON_IsObject(pl)) {
                        cJSON_AddNumberToObject(pl, "selected_option_index", option_idx);
                        if (item->options[option_idx][0] != '\0') {
                            cJSON_AddStringToObject(pl, "selected_option_label",
                                                    item->options[option_idx]);
                        }
                        if (cJSON_PrintPreallocated(root, s_json_scratch, 8192, false)) {
                            ws_tx_prepare_text_locked(&tx, s_json_scratch, strlen(s_json_scratch));
                            prepared_enriched = true;
                        }
                    }
                    cJSON_Delete(root);
                }
            }
            if (!prepared_enriched) {
                ws_tx_prepare_text_locked(&tx, s_json_scratch, out_len);
            }
        }
    }
    net_tx_unlock();
    ws_tx_commit_text(&tx, BOTBOD_WS_SEND_TEXT_TIMEOUT_MS);
}

void botbod_net_send_approval_decision(const botbod_ui_approval_item_t *item,
                                       bool approve, bool timed_out,
                                       bool from_touch) {
    if (botbod_net_is_voice_session_active()) {
        botbod_net_close_voice_session("approval_preempt");
    }
    int idx = timed_out ? -1 : (approve ? 0 : (item && item->option_count > 1u ? (int)(item->option_count - 1u) : 1));
    send_approval_decision_enum(
        item,
        approve ? BBP_DECISION_APPROVE : BBP_DECISION_DENY,
        idx,
        timed_out,
        from_touch);
}

void botbod_net_send_approval_choice(const botbod_ui_approval_item_t *item,
                                     int option_idx, bool timed_out,
                                     bool from_touch) {
    if (!item) {
        return;
    }
    if (botbod_net_is_voice_session_active()) {
        botbod_net_close_voice_session("approval_preempt");
    }
    bbp_approval_decision_t dec = BBP_DECISION_DENY;
    if (timed_out) {
        dec = BBP_DECISION_TIMEOUT;
    } else if (option_idx == 0) {
        dec = BBP_DECISION_APPROVE;
    } else if (item->option_count > 2u && option_idx > 0 &&
               (size_t)option_idx + 1u < item->option_count) {
        /* 多选项审批的中间中性/暂缓项上报 CANCELLED 并附带真实 selected_option_index/label，绝不按 DENY 误报 */
        dec = BBP_DECISION_CANCELLED;
    } else {
        dec = BBP_DECISION_DENY;
    }
    send_approval_decision_enum(item, dec, option_idx, timed_out, from_touch);
}

void botbod_net_send_bot_switch(const char *target_bot_id) {
    if (!target_bot_id) {
        return;
    }
    /* 切换智能体前先优雅结束当前实时语音通话，防止旧会话串流到新智能体 */
    if (botbod_net_is_voice_session_active()) {
        botbod_net_close_voice_session("bot_switch");
    }
    ws_detached_tx_t tx = {0};
    net_tx_lock();
    if (s_tx_env && s_bbp_ctx) {
        uint64_t seq = 0;
        bbp_client_alloc_seq(s_bbp_ctx, &seq);
        bbp_envelope_init(s_tx_env, BBP_MSG_BOT_SWITCH);
        snprintf(s_tx_env->id, sizeof(s_tx_env->id), "sw-%llu", (unsigned long long)seq);
        s_tx_env->ts = now_ms();
        s_tx_env->seq = seq;
        s_tx_env->payload.bot_switch.direction = BBP_SWITCH_REQUEST;
        s_tx_env->payload.bot_switch.has_target_bot_id = true;
        net_copy_cstr(s_tx_env->payload.bot_switch.target_bot_id,
                      sizeof(s_tx_env->payload.bot_switch.target_bot_id), target_bot_id);
        ws_tx_prepare_envelope_locked(&tx, s_tx_env);
    }
    net_tx_unlock();
    ws_tx_commit_text(&tx, BOTBOD_WS_SEND_TEXT_TIMEOUT_MS);
}

static void prepare_begin_voice_turn_locked(ws_detached_tx_t *tx) {
    memset(tx, 0, sizeof(*tx));
    apply_pending_voice_reset_locked();
    if (!s_tx_env || !s_bbp_ctx || !atomic_load(&s_ws_connected)) {
        return;
    }
    s_turn_counter++;
    s_audio_seq = 0;
    s_audio_ts_ms = 0u;
    s_vtx_dropped = 0u;
    snprintf(s_active_turn_id, sizeof(s_active_turn_id), "t-%lu", (unsigned long)s_turn_counter);
    uint64_t seq = 0;
    bbp_client_alloc_seq(s_bbp_ctx, &seq);
    bbp_envelope_init(s_tx_env, BBP_MSG_TURN_START);
    snprintf(s_tx_env->id, sizeof(s_tx_env->id), "ts-%llu", (unsigned long long)seq);
    s_tx_env->ts = now_ms();
    s_tx_env->seq = seq;
    net_copy_cstr(s_tx_env->payload.turn_start.turn_id,
                  sizeof(s_tx_env->payload.turn_start.turn_id), s_active_turn_id);
    s_tx_env->payload.turn_start.modality = BBP_MODALITY_VOICE;
    s_tx_env->payload.turn_start.has_codec = true;
    s_tx_env->payload.turn_start.codec = BBP_CODEC_PCM16LE;
    s_tx_env->payload.turn_start.has_sample_rate = true;
    s_tx_env->payload.turn_start.sample_rate = 16000u;
    ws_tx_prepare_envelope_locked(tx, s_tx_env);
}

static void send_voice_turn_begin_now(void) {
    ws_detached_tx_t tx = {0};
    char tid_snap[48] = "";
    net_tx_lock();
    prepare_begin_voice_turn_locked(&tx);
    net_copy_cstr(tid_snap, sizeof(tid_snap), s_active_turn_id);
    net_tx_unlock();
    ws_tx_commit_text(&tx, BOTBOD_WS_SEND_TEXT_TIMEOUT_MS);
    ESP_LOGI(TAG, "已发送语音回合开始 turn.start (turn=%s, ws=%d)",
             tid_snap[0] ? tid_snap : "-", atomic_load(&s_ws_connected) ? 1 : 0);
}

static void send_voice_pcm_now(const int16_t *pcm, size_t samples, uint8_t frame_ms, bool eos) {
    if (botbod_app_get_mic_muted()) {
        return;
    }
    if (!eos && (!pcm || samples == 0u)) {
        return;
    }
    ws_detached_tx_t start_tx = {0};
    esp_websocket_client_handle_t audio_ws = NULL;
    uint32_t audio_seq = 0u;
    uint32_t audio_ts = 0u;

    net_tx_lock();
    apply_pending_voice_reset_locked();
    bool vs_active_now = atomic_load_explicit(&s_vs_active, memory_order_acquire);
    bool vs_can_send =
        (!eos && atomic_load_explicit(&s_ws_connected, memory_order_acquire) &&
         atomic_load_explicit(&s_vs_open, memory_order_acquire) &&
         !atomic_load_explicit(&s_vs_echo_gated, memory_order_acquire));
    /* 若单回合持续监听期间网络刚重连恢复，且未处于实时通话态，自动补发 turn.start 无缝续传 */
    if (!eos && !vs_active_now && atomic_load(&s_ws_connected) &&
        s_active_turn_id[0] == '\0' && botbod_app_is_talking()) {
        prepare_begin_voice_turn_locked(&start_tx);
    }
    /* 实时通话活跃时严格只看 vs_can_send，严禁被残留 s_active_turn_id 绕过防回声门控 */
    bool can_send_audio = vs_active_now ? vs_can_send : (s_active_turn_id[0] != '\0');
    if (can_send_audio) {
        audio_ws = ws_tx_acquire_locked();
        if (audio_ws) {
            uint32_t seq_now = s_audio_seq++;
            audio_seq = seq_now;
            audio_ts = s_audio_ts_ms;
            s_audio_ts_ms += (uint32_t)frame_ms;
        }
    }
    net_tx_unlock();

    if (start_tx.ws) {
        ws_tx_commit_text(&start_tx, BOTBOD_WS_SEND_TEXT_TIMEOUT_MS);
    }
    if (audio_ws) {
        ws_voice_frame_send_detached(audio_ws, audio_seq, audio_ts, frame_ms, pcm, samples, eos,
                                     eos ? BOTBOD_WS_SEND_EOS_TIMEOUT_MS
                                         : BOTBOD_WS_SEND_AUDIO_TIMEOUT_MS);
    }
}

static void send_voice_turn_end_now(void) {
    ws_detached_tx_t end_tx = {0};
    esp_websocket_client_handle_t eos_ws = NULL;
    uint32_t eos_seq = 0u;
    uint32_t eos_ts = 0u;
    char tid_snap[48] = "";

    net_tx_lock();
    apply_pending_voice_reset_locked();
    if (s_tx_env && s_bbp_ctx && atomic_load(&s_ws_connected) && s_active_turn_id[0] != '\0') {
        net_copy_cstr(tid_snap, sizeof(tid_snap), s_active_turn_id);
        eos_ws = ws_tx_acquire_locked();
        if (eos_ws) {
            eos_seq = s_audio_seq++;
            eos_ts = s_audio_ts_ms;
        }
        uint64_t seq = 0;
        bbp_client_alloc_seq(s_bbp_ctx, &seq);
        bbp_envelope_init(s_tx_env, BBP_MSG_TURN_END);
        snprintf(s_tx_env->id, sizeof(s_tx_env->id), "te-%llu", (unsigned long long)seq);
        s_tx_env->ts = now_ms();
        s_tx_env->seq = seq;
        net_copy_cstr(s_tx_env->payload.turn_end.turn_id,
                      sizeof(s_tx_env->payload.turn_end.turn_id), s_active_turn_id);
        s_tx_env->payload.turn_end.reason = BBP_TURN_END_BUTTON_RELEASED;
        s_tx_env->payload.turn_end.total_audio_frames = s_audio_seq;
        ws_tx_prepare_envelope_locked(&end_tx, s_tx_env);
    }
    /* 无论在线与否一律清空当前语音回合状态，确保离线关闭后不会残留脏回合 */
    s_active_turn_id[0] = '\0';
    net_tx_unlock();

    /* 先发送流尾 eos=true 标记帧，再发送 turn.end 闭合语音回合（独立发包线程串行发，零阻塞按键） */
    if (eos_ws) {
        ws_voice_frame_send_detached(eos_ws, eos_seq, eos_ts, 20u, NULL, 0u, true,
                                     BOTBOD_WS_SEND_EOS_TIMEOUT_MS);
    }
    ws_tx_commit_text(&end_tx, BOTBOD_WS_SEND_TEXT_TIMEOUT_MS);
    ESP_LOGI(TAG, "已提交语音回合结束 turn.end (turn=%s, frames=%lu, dropped=%lu, ws=%d)",
             tid_snap[0] ? tid_snap : "-", (unsigned long)eos_seq,
             (unsigned long)s_vtx_dropped, atomic_load(&s_ws_connected) ? 1 : 0);
}

static bool voice_tx_enqueue(ws_voice_tx_kind_t kind,
                             const int16_t *pcm,
                             size_t samples,
                             bool eos) {
    if (!s_vtx_ring || !s_vtx_mutex || !s_vtx_sem) {
        return false;
    }
    if (samples > BOTBOD_VOICE_TX_MAX_SAMPLES) {
        samples = BOTBOD_VOICE_TX_MAX_SAMPLES;
    }
    bool enqueued = false;
    if (xSemaphoreTake(s_vtx_mutex, pdMS_TO_TICKS(10)) == pdTRUE) {
        if (s_vtx_count >= BOTBOD_VOICE_TX_QUEUE_CAP) {
            if (kind == WS_VTX_PCM) {
                /* 队列满时仅淘汰最旧音频帧，绝不丢弃控制帧（BEGIN/END） */
                if (s_vtx_ring[s_vtx_head].kind == WS_VTX_PCM) {
                    s_vtx_head = (s_vtx_head + 1u) % BOTBOD_VOICE_TX_QUEUE_CAP;
                    s_vtx_count--;
                    s_vtx_dropped++;
                } else {
                    s_vtx_dropped++;
                    xSemaphoreGive(s_vtx_mutex);
                    return true;
                }
            } else {
                /* 控制事件最高优先级：强制腾出最旧槽位保证起止命令绝不丢失 */
                s_vtx_head = (s_vtx_head + 1u) % BOTBOD_VOICE_TX_QUEUE_CAP;
                s_vtx_count--;
                s_vtx_dropped++;
            }
        }
        ws_voice_tx_item_t *slot = &s_vtx_ring[s_vtx_tail];
        memset(slot, 0, sizeof(*slot));
        slot->kind = (uint8_t)kind;
        slot->eos = eos;
        slot->samples = (uint16_t)samples;
        if (pcm && samples > 0u) {
            memcpy(slot->u.pcm, pcm, samples * sizeof(int16_t));
        }
        s_vtx_tail = (s_vtx_tail + 1u) % BOTBOD_VOICE_TX_QUEUE_CAP;
        s_vtx_count++;
        atomic_store_explicit(&s_vtx_busy, true, memory_order_release);
        enqueued = true;
        xSemaphoreGive(s_vtx_mutex);
    }
    if (enqueued) {
        xSemaphoreGive(s_vtx_sem);
    }
    return enqueued;
}

/* 原地剔除待发队列中积压的旧 PCM 帧（保留全部控制指令），确保打断/门控/挂断零延迟生效 */
static void voice_tx_purge_pending_pcm(void) {
    atomic_fetch_add_explicit(&s_vtx_clear_gen, 1u, memory_order_release);
    if (!s_vtx_ring || !s_vtx_mutex) {
        return;
    }
    if (xSemaphoreTake(s_vtx_mutex, pdMS_TO_TICKS(15)) == pdTRUE) {
        size_t keep = 0u;
        for (size_t i = 0u; i < s_vtx_count; ++i) {
            size_t src_idx = (s_vtx_head + i) % BOTBOD_VOICE_TX_QUEUE_CAP;
            if (s_vtx_ring[src_idx].kind != WS_VTX_PCM) {
                size_t dst_idx = (s_vtx_head + keep) % BOTBOD_VOICE_TX_QUEUE_CAP;
                if (dst_idx != src_idx) {
                    s_vtx_ring[dst_idx] = s_vtx_ring[src_idx];
                }
                keep++;
            }
        }
        s_vtx_count = keep;
        s_vtx_tail = (s_vtx_head + keep) % BOTBOD_VOICE_TX_QUEUE_CAP;
        xSemaphoreGive(s_vtx_mutex);
    }
}

static bool voice_tx_enqueue_vs(ws_voice_tx_kind_t kind,
                                const char *session_id,
                                const char *bot_id,
                                const char *reason,
                                bool purge_pcm_first) {
    if (!s_vtx_ring || !s_vtx_mutex || !s_vtx_sem) {
        return false;
    }
    if (purge_pcm_first) {
        voice_tx_purge_pending_pcm();
    }
    bool enqueued = false;
    if (xSemaphoreTake(s_vtx_mutex, pdMS_TO_TICKS(15)) == pdTRUE) {
        if (s_vtx_count >= BOTBOD_VOICE_TX_QUEUE_CAP) {
            s_vtx_head = (s_vtx_head + 1u) % BOTBOD_VOICE_TX_QUEUE_CAP;
            s_vtx_count--;
            s_vtx_dropped++;
        }
        ws_voice_tx_item_t *slot = &s_vtx_ring[s_vtx_tail];
        memset(slot, 0, sizeof(*slot));
        slot->kind = (uint8_t)kind;
        if (session_id && session_id[0]) {
            net_copy_cstr(slot->u.vs.session_id, sizeof(slot->u.vs.session_id), session_id);
        }
        if (bot_id && bot_id[0]) {
            net_copy_cstr(slot->u.vs.bot_id, sizeof(slot->u.vs.bot_id), bot_id);
        }
        if (reason && reason[0]) {
            net_copy_cstr(slot->u.vs.reason, sizeof(slot->u.vs.reason), reason);
        }
        s_vtx_tail = (s_vtx_tail + 1u) % BOTBOD_VOICE_TX_QUEUE_CAP;
        s_vtx_count++;
        atomic_store_explicit(&s_vtx_busy, true, memory_order_release);
        enqueued = true;
        xSemaphoreGive(s_vtx_mutex);
    }
    if (enqueued) {
        xSemaphoreGive(s_vtx_sem);
    }
    return enqueued;
}

static bool is_valid_bbp_bot_id(const char *s) {
    if (!s) {
        return false;
    }
    size_t n = strlen(s);
    if (n < 3u || n > 64u) {
        return false;
    }
    for (size_t i = 0u; i < n; ++i) {
        char c = s[i];
        bool alnum = (c >= 'a' && c <= 'z') || (c >= '0' && c <= '9');
        if (i == 0u || i + 1u == n) {
            if (!alnum) {
                return false;
            }
        } else if (!alnum && c != '-') {
            return false;
        }
    }
    return true;
}

static void send_turn_cancel_for_id(const char *explicit_turn_id, const char *reason);

static void send_voice_session_ctrl_now(const char *action,
                                        const char *session_id,
                                        const char *bot_id,
                                        const char *reason) {
    if (!action || !action[0] || !session_id || !session_id[0]) {
        return;
    }
    ws_detached_tx_t tx = {0};
    bool is_open = (strcmp(action, "open") == 0);
    const char *id_prefix = is_open ? "vso" : ((strcmp(action, "barge_in") == 0) ? "vsb" : "vsc");

    if (is_open) {
        /* 打开全双工 voice.session 前确保取消并清空任何残留单回合，避免网关把实时音频截流进旧回合 */
        bool has_stale_turn = false;
        net_tx_lock();
        apply_pending_voice_reset_locked();
        has_stale_turn = (s_active_turn_id[0] != '\0');
        net_tx_unlock();
        if (has_stale_turn) {
            send_turn_cancel_for_id(NULL, "voice_session_open");
        }
    }

    net_tx_lock();
    if (is_open) {
        s_active_turn_id[0] = '\0';
        s_audio_seq = 0u;
        s_audio_ts_ms = 0u;
        s_vtx_dropped = 0u;
    }
    if (s_ws && atomic_load(&s_ws_connected) && s_bbp_ctx && s_json_scratch) {
        uint64_t seq = 0;
        bbp_client_alloc_seq(s_bbp_ctx, &seq);
        cJSON *root = cJSON_CreateObject();
        if (root) {
            char idbuf[32];
            snprintf(idbuf, sizeof(idbuf), "%s-%llu", id_prefix, (unsigned long long)seq);
            cJSON_AddStringToObject(root, "version", "1.0");
            cJSON_AddStringToObject(root, "type", "voice.session");
            cJSON_AddStringToObject(root, "id", idbuf);
            cJSON_AddNumberToObject(root, "ts", (double)now_ms());
            cJSON_AddNumberToObject(root, "seq", (double)seq);
            cJSON *pl = cJSON_AddObjectToObject(root, "payload");
            if (pl) {
                cJSON_AddStringToObject(pl, "session_id", session_id);
                cJSON_AddStringToObject(pl, "action", action);
                if (is_open) {
                    if (is_valid_bbp_bot_id(bot_id)) {
                        cJSON_AddStringToObject(pl, "bot_id", bot_id);
                    }
                    cJSON_AddStringToObject(pl, "codec", "pcm16le");
                    cJSON_AddNumberToObject(pl, "sample_rate", 16000.0);
                    cJSON_AddNumberToObject(pl, "frame_ms", 20.0);
                } else if (reason && reason[0]) {
                    cJSON_AddStringToObject(pl, "reason", reason);
                }
            }
            if (cJSON_PrintPreallocated(root, s_json_scratch, 8192, false)) {
                ws_tx_prepare_text_locked(&tx, s_json_scratch, strlen(s_json_scratch));
            }
            cJSON_Delete(root);
        }
    }
    net_tx_unlock();

    ws_tx_commit_text(&tx, BOTBOD_WS_SEND_TEXT_TIMEOUT_MS);
    ESP_LOGI(TAG, "已发送实时语音控制帧 voice.session (action=%s, sid=%s, bot=%s, reason=%s, ws=%d)",
             action, session_id, (bot_id && bot_id[0]) ? bot_id : "-",
             (reason && reason[0]) ? reason : "-",
             atomic_load(&s_ws_connected) ? 1 : 0);
}

static void send_turn_cancel_for_id(const char *explicit_turn_id, const char *reason) {
    ws_detached_tx_t cancel_tx = {0};
    char tid_snap[64] = "";

    net_tx_lock();
    apply_pending_voice_reset_locked();
    if (explicit_turn_id && explicit_turn_id[0] != '\0') {
        net_copy_cstr(tid_snap, sizeof(tid_snap), explicit_turn_id);
    } else if (s_active_turn_id[0] != '\0') {
        net_copy_cstr(tid_snap, sizeof(tid_snap), s_active_turn_id);
    }
    if (s_bbp_ctx && atomic_load(&s_ws_connected) && s_json_scratch && tid_snap[0] != '\0') {
        uint64_t seq = 0;
        bbp_client_alloc_seq(s_bbp_ctx, &seq);
        const char *safe_reason = (reason && reason[0]) ? reason : "user_interrupt";
        cJSON *root = cJSON_CreateObject();
        if (root) {
            char idbuf[32];
            snprintf(idbuf, sizeof(idbuf), "tc-%llu", (unsigned long long)seq);
            cJSON_AddStringToObject(root, "version", "1.0");
            cJSON_AddStringToObject(root, "type", "turn.cancel");
            cJSON_AddStringToObject(root, "id", idbuf);
            cJSON_AddNumberToObject(root, "ts", (double)now_ms());
            cJSON_AddNumberToObject(root, "seq", (double)seq);
            cJSON *pl = cJSON_AddObjectToObject(root, "payload");
            if (pl) {
                cJSON_AddStringToObject(pl, "turn_id", tid_snap);
                cJSON_AddStringToObject(pl, "reason", safe_reason);
            }
            if (cJSON_PrintPreallocated(root, s_json_scratch, 8192, false)) {
                ws_tx_prepare_text_locked(&cancel_tx, s_json_scratch, strlen(s_json_scratch));
            }
            cJSON_Delete(root);
        }
    }
    if (!explicit_turn_id || !explicit_turn_id[0] || strcmp(s_active_turn_id, tid_snap) == 0) {
        s_active_turn_id[0] = '\0';
    }
    net_tx_unlock();

    ws_tx_commit_text(&cancel_tx, BOTBOD_WS_SEND_TEXT_TIMEOUT_MS);
    if (tid_snap[0] != '\0') {
        ESP_LOGI(TAG, "已发送语音回合取消 turn.cancel (turn=%s, reason=%s)",
                 tid_snap, (reason && reason[0]) ? reason : "user_interrupt");
    }
}

static void send_voice_turn_cancel_now(const char *reason) {
    send_turn_cancel_for_id(NULL, (reason && reason[0]) ? reason : "mic_muted");
}

static void send_audio_progress_event(const char *message_id,
                                      uint32_t generation,
                                      uint32_t played_samples,
                                      uint32_t buffer_ms,
                                      uint32_t underruns,
                                      const char *state) {
    if (!message_id || !message_id[0]) {
        return;
    }
    const char *safe_state = (state && state[0]) ? state : "playing";
    ws_detached_tx_t tx = {0};
    net_tx_lock();
    if (s_ws && atomic_load(&s_ws_connected) && s_bbp_ctx && s_json_scratch) {
        uint64_t seq = 0;
        bbp_client_alloc_seq(s_bbp_ctx, &seq);
        cJSON *root = cJSON_CreateObject();
        if (root) {
            char idbuf[32];
            snprintf(idbuf, sizeof(idbuf), "aprg-%llu", (unsigned long long)seq);
            cJSON_AddStringToObject(root, "version", "1.0");
            cJSON_AddStringToObject(root, "type", "audio.progress");
            cJSON_AddStringToObject(root, "id", idbuf);
            cJSON_AddNumberToObject(root, "ts", (double)now_ms());
            cJSON_AddNumberToObject(root, "seq", (double)seq);
            cJSON *pl = cJSON_AddObjectToObject(root, "payload");
            if (pl) {
                cJSON_AddStringToObject(pl, "message_id", message_id);
                cJSON_AddNumberToObject(pl, "generation", (double)generation);
                cJSON_AddNumberToObject(pl, "played_samples", (double)played_samples);
                cJSON_AddNumberToObject(pl, "buffer_ms", (double)buffer_ms);
                cJSON_AddNumberToObject(pl, "sample_rate_hz", (double)BOTBOD_AUDIO_RX_SAMPLE_RATE_HZ);
                cJSON_AddNumberToObject(pl, "underruns", (double)underruns);
                cJSON_AddStringToObject(pl, "state", safe_state);
            }
            if (cJSON_PrintPreallocated(root, s_json_scratch, 8192, false)) {
                ws_tx_prepare_text_locked(&tx, s_json_scratch, strlen(s_json_scratch));
            }
            cJSON_Delete(root);
        }
    }
    net_tx_unlock();
    ws_tx_commit_text(&tx, BOTBOD_AUDIO_RX_PROGRESS_TIMEOUT_MS);
}

static void send_audio_played_receipt(const char *message_id,
                                      uint32_t generation,
                                      uint32_t played_samples,
                                      uint32_t buffer_ms,
                                      uint32_t underruns,
                                      bool stopped_by_user,
                                      uint32_t prebuf_ms) {
    if (!message_id || !message_id[0]) {
        return;
    }
    if (!stopped_by_user && played_samples == 0u) {
        return;
    }
    ws_detached_tx_t tx = {0};
    net_tx_lock();
    if (s_ws && atomic_load(&s_ws_connected) && s_bbp_ctx && s_json_scratch) {
        uint64_t seq = 0;
        bbp_client_alloc_seq(s_bbp_ctx, &seq);
        cJSON *root = cJSON_CreateObject();
        if (root) {
            char idbuf[32];
            snprintf(idbuf, sizeof(idbuf), "aply-%llu", (unsigned long long)seq);
            cJSON_AddStringToObject(root, "version", "1.0");
            cJSON_AddStringToObject(root, "type", "audio.played");
            cJSON_AddStringToObject(root, "id", idbuf);
            cJSON_AddNumberToObject(root, "ts", (double)now_ms());
            cJSON_AddNumberToObject(root, "seq", (double)seq);
            cJSON *pl = cJSON_AddObjectToObject(root, "payload");
            if (pl) {
                cJSON_AddStringToObject(pl, "message_id", message_id);
                cJSON_AddNumberToObject(pl, "generation", (double)generation);
                cJSON_AddNumberToObject(pl, "played_samples", (double)played_samples);
                cJSON_AddNumberToObject(pl, "buffer_ms", (double)buffer_ms);
                cJSON_AddNumberToObject(pl, "sample_rate_hz", (double)BOTBOD_AUDIO_RX_SAMPLE_RATE_HZ);
                cJSON_AddNumberToObject(pl, "underruns", (double)underruns);
                cJSON_AddBoolToObject(pl, "stopped_by_user", stopped_by_user);
                cJSON_AddNumberToObject(pl, "prebuf_ms", (double)prebuf_ms);
                cJSON_AddStringToObject(pl, "detail",
                                        stopped_by_user ? "stopped_by_user" : "device_i2s_completed");
            }
            if (cJSON_PrintPreallocated(root, s_json_scratch, 8192, false)) {
                ws_tx_prepare_text_locked(&tx, s_json_scratch, strlen(s_json_scratch));
            }
            cJSON_Delete(root);
        }
    }
    net_tx_unlock();
    ws_tx_commit_text(&tx, BOTBOD_WS_SEND_TEXT_TIMEOUT_MS);
}

static void audio_telem_reset(void) {
    if (s_audio_telem_mutex && xSemaphoreTake(s_audio_telem_mutex, pdMS_TO_TICKS(10)) == pdTRUE) {
        memset(&s_audio_telem_prog, 0, sizeof(s_audio_telem_prog));
        s_audio_telem_played_head = 0u;
        s_audio_telem_played_tail = 0u;
        s_audio_telem_played_count = 0u;
        xSemaphoreGive(s_audio_telem_mutex);
    }
}

static void audio_telem_enqueue_progress(const char *message_id,
                                         uint32_t generation,
                                         uint32_t played_samples,
                                         uint32_t buffer_ms,
                                         uint32_t underruns,
                                         const char *state) {
    if (!message_id || !message_id[0]) {
        return;
    }
    if (!atomic_load_explicit(&s_hub_supports_audio_telemetry, memory_order_acquire) ||
        !atomic_load(&s_ws_connected) || !s_audio_telem_mutex) {
        return;
    }
    if (xSemaphoreTake(s_audio_telem_mutex, pdMS_TO_TICKS(5)) == pdTRUE) {
        s_audio_telem_prog.pending = true;
        net_copy_cstr(s_audio_telem_prog.message_id, sizeof(s_audio_telem_prog.message_id),
                      message_id);
        s_audio_telem_prog.generation = generation;
        s_audio_telem_prog.played_samples = played_samples;
        s_audio_telem_prog.buffer_ms = buffer_ms;
        s_audio_telem_prog.underruns = underruns;
        net_copy_cstr(s_audio_telem_prog.state, sizeof(s_audio_telem_prog.state),
                      (state && state[0]) ? state : "playing");
        xSemaphoreGive(s_audio_telem_mutex);
        if (s_vtx_sem) {
            (void)xSemaphoreGive(s_vtx_sem);
        }
    }
}

static void audio_telem_enqueue_played(const char *message_id,
                                       uint32_t generation,
                                       uint32_t played_samples,
                                       uint32_t buffer_ms,
                                       uint32_t underruns,
                                       bool stopped_by_user,
                                       uint32_t prebuf_ms) {
    if (!message_id || !message_id[0]) {
        return;
    }
    if (!stopped_by_user && played_samples == 0u) {
        return;
    }
    if (!atomic_load_explicit(&s_hub_supports_audio_telemetry, memory_order_acquire) ||
        !atomic_load(&s_ws_connected) || !s_audio_telem_mutex) {
        return;
    }
    if (xSemaphoreTake(s_audio_telem_mutex, pdMS_TO_TICKS(5)) == pdTRUE) {
        /* 若队列已满则淘汰最旧一条，保证最新终态回执必定入队 */
        if (s_audio_telem_played_count >= BOTBOD_AUDIO_TELEM_PLAYED_CAP) {
            s_audio_telem_played_head =
                (s_audio_telem_played_head + 1u) % BOTBOD_AUDIO_TELEM_PLAYED_CAP;
            s_audio_telem_played_count--;
        }
        audio_played_telem_t *slot = &s_audio_telem_played[s_audio_telem_played_tail];
        memset(slot, 0, sizeof(*slot));
        net_copy_cstr(slot->message_id, sizeof(slot->message_id), message_id);
        slot->generation = generation;
        slot->played_samples = played_samples;
        slot->buffer_ms = buffer_ms;
        slot->underruns = underruns;
        slot->stopped_by_user = stopped_by_user;
        slot->prebuf_ms = prebuf_ms;
        s_audio_telem_played_tail =
            (s_audio_telem_played_tail + 1u) % BOTBOD_AUDIO_TELEM_PLAYED_CAP;
        s_audio_telem_played_count++;
        /* 已产生终态回执时清除同流旧进度，避免乱序发送 */
        if (s_audio_telem_prog.pending &&
            strcmp(s_audio_telem_prog.message_id, message_id) == 0) {
            s_audio_telem_prog.pending = false;
        }
        xSemaphoreGive(s_audio_telem_mutex);
        if (s_vtx_sem) {
            (void)xSemaphoreGive(s_vtx_sem);
        }
    }
}

static void audio_telem_drain_once(void) {
    if (!s_audio_telem_mutex) {
        return;
    }
    /* 1. 优先排空全部终态回执 audio.played */
    for (size_t i = 0u; i < BOTBOD_AUDIO_TELEM_PLAYED_CAP; ++i) {
        audio_played_telem_t item;
        bool has_played = false;
        if (xSemaphoreTake(s_audio_telem_mutex, pdMS_TO_TICKS(10)) == pdTRUE) {
            if (s_audio_telem_played_count > 0u) {
                item = s_audio_telem_played[s_audio_telem_played_head];
                s_audio_telem_played_head =
                    (s_audio_telem_played_head + 1u) % BOTBOD_AUDIO_TELEM_PLAYED_CAP;
                s_audio_telem_played_count--;
                has_played = true;
            }
            xSemaphoreGive(s_audio_telem_mutex);
        }
        if (!has_played) {
            break;
        }
        if (atomic_load_explicit(&s_hub_supports_audio_telemetry, memory_order_acquire) &&
            atomic_load(&s_ws_connected)) {
            send_audio_played_receipt(item.message_id, item.generation, item.played_samples,
                                      item.buffer_ms, item.underruns, item.stopped_by_user,
                                      item.prebuf_ms);
        }
    }
    /* 2. 仅在当前没有待发用户语音帧时发送最新一帧 audio.progress，绝不抢占上行录音带宽 */
    size_t vtx_pending = 0u;
    if (s_vtx_mutex && xSemaphoreTake(s_vtx_mutex, pdMS_TO_TICKS(5)) == pdTRUE) {
        vtx_pending = s_vtx_count;
        xSemaphoreGive(s_vtx_mutex);
    }
    if (vtx_pending > 0u) {
        return;
    }
    audio_progress_telem_t prog;
    bool has_prog = false;
    if (xSemaphoreTake(s_audio_telem_mutex, pdMS_TO_TICKS(10)) == pdTRUE) {
        if (s_audio_telem_prog.pending) {
            prog = s_audio_telem_prog;
            s_audio_telem_prog.pending = false;
            has_prog = true;
        }
        xSemaphoreGive(s_audio_telem_mutex);
    }
    if (has_prog &&
        atomic_load_explicit(&s_hub_supports_audio_telemetry, memory_order_acquire) &&
        atomic_load(&s_ws_connected)) {
        send_audio_progress_event(prog.message_id, prog.generation, prog.played_samples,
                                  prog.buffer_ms, prog.underruns, prog.state);
    }
}

static void send_proactive_notice_ui_state(const botbod_proactive_notice_t *notice,
                                           const botbod_proactive_policy_t *policy) {
    if (!notice || !policy) {
        return;
    }
    ws_detached_tx_t tx = {0};
    net_tx_lock();
    if (s_ws && atomic_load(&s_ws_connected) && s_bbp_ctx && s_json_scratch) {
        uint64_t seq = 0;
        bbp_client_alloc_seq(s_bbp_ctx, &seq);
        cJSON *root = cJSON_CreateObject();
        if (root) {
            char idbuf[32];
            snprintf(idbuf, sizeof(idbuf), "pn-%llu", (unsigned long long)seq);
            cJSON_AddStringToObject(root, "version", "1.0");
            cJSON_AddStringToObject(root, "type", "ui.state");
            cJSON_AddStringToObject(root, "id", idbuf);
            cJSON_AddNumberToObject(root, "ts", (double)now_ms());
            cJSON_AddNumberToObject(root, "seq", (double)seq);
            cJSON *pl = cJSON_AddObjectToObject(root, "payload");
            if (pl) {
                cJSON_AddStringToObject(pl, "widget_id", "proactive.notice");
                if (notice->notice_id[0] != '\0') {
                    cJSON_AddStringToObject(pl, "card_id", notice->notice_id);
                    cJSON_AddStringToObject(pl, "notice_id", notice->notice_id);
                }
                if (notice->job_id[0] != '\0') {
                    cJSON_AddStringToObject(pl, "job_id", notice->job_id);
                }
                if (notice->command_id[0] != '\0') {
                    cJSON_AddStringToObject(pl, "command_id", notice->command_id);
                }
                cJSON_AddNumberToObject(pl, "generation", (double)notice->generation);
                cJSON_AddStringToObject(pl, "state",
                                        (policy->ui_state && policy->ui_state[0])
                                            ? policy->ui_state
                                            : "idle");
                cJSON_AddNumberToObject(pl, "badge_count", (double)notice->badge_count);
                cJSON_AddBoolToObject(pl, "silent_only", !policy->allow_audio);
                cJSON_AddBoolToObject(pl, "screen_woken", policy->allow_wake_screen);
            }
            if (cJSON_PrintPreallocated(root, s_json_scratch, 8192, false)) {
                ws_tx_prepare_text_locked(&tx, s_json_scratch, strlen(s_json_scratch));
            }
            cJSON_Delete(root);
        }
    }
    net_tx_unlock();
    ws_tx_commit_text(&tx, BOTBOD_WS_SEND_TEXT_TIMEOUT_MS);
}

void botbod_net_send_proactive_notice_ack(const botbod_proactive_notice_t *notice,
                                          const char *ack_text) {
    if (!notice) {
        return;
    }
    ws_detached_tx_t tx = {0};
    net_tx_lock();
    if (s_ws && atomic_load(&s_ws_connected) && s_bbp_ctx && s_json_scratch) {
        uint64_t seq = 0;
        bbp_client_alloc_seq(s_bbp_ctx, &seq);
        cJSON *root = cJSON_CreateObject();
        if (root) {
            char idbuf[32];
            snprintf(idbuf, sizeof(idbuf), "pnack-%llu", (unsigned long long)seq);
            cJSON_AddStringToObject(root, "version", "1.0");
            cJSON_AddStringToObject(root, "type", "ui.state");
            cJSON_AddStringToObject(root, "id", idbuf);
            cJSON_AddNumberToObject(root, "ts", (double)now_ms());
            cJSON_AddNumberToObject(root, "seq", (double)seq);
            cJSON *pl = cJSON_AddObjectToObject(root, "payload");
            if (pl) {
                cJSON_AddStringToObject(pl, "widget_id", "proactive.notice");
                if (notice->notice_id[0] != '\0') {
                    cJSON_AddStringToObject(pl, "card_id", notice->notice_id);
                    cJSON_AddStringToObject(pl, "notice_id", notice->notice_id);
                }
                if (notice->job_id[0] != '\0') {
                    cJSON_AddStringToObject(pl, "job_id", notice->job_id);
                }
                if (notice->command_id[0] != '\0') {
                    cJSON_AddStringToObject(pl, "command_id", notice->command_id);
                }
                cJSON_AddNumberToObject(pl, "generation", (double)notice->generation);
                cJSON_AddStringToObject(pl, "state", "interacted");
                cJSON_AddStringToObject(pl, "selected_action_id", "proactive_ack");
                cJSON_AddNumberToObject(pl, "badge_count", 0.0);
                cJSON_AddStringToObject(pl, "ack_text",
                                        (ack_text && ack_text[0]) ? ack_text : "已在圆屏查看");
            }
            if (cJSON_PrintPreallocated(root, s_json_scratch, 8192, false)) {
                ws_tx_prepare_text_locked(&tx, s_json_scratch, strlen(s_json_scratch));
            }
            cJSON_Delete(root);
        }
    }
    net_tx_unlock();
    ws_tx_commit_text(&tx, BOTBOD_WS_SEND_TEXT_TIMEOUT_MS);
    ESP_LOGI(TAG, "已上报主动通知用户已阅确认 (notice=%s, job=%s)",
             notice->notice_id[0] ? notice->notice_id : "-",
             notice->job_id[0] ? notice->job_id : "-");
}

static void voice_tx_task(void *arg) {
    (void)arg;
    size_t batch_frames = 0u;
    size_t batch_samples = 0u;
    uint32_t seen_clear_gen = (uint32_t)atomic_load_explicit(&s_vtx_clear_gen, memory_order_acquire);

    while (1) {
        (void)xSemaphoreTake(s_vtx_sem, pdMS_TO_TICKS(100));
        while (s_vtx_ring && s_vtx_cur && s_vtx_mutex) {
            uint32_t cur_clear_gen =
                (uint32_t)atomic_load_explicit(&s_vtx_clear_gen, memory_order_acquire);
            if (cur_clear_gen != seen_clear_gen) {
                /* 关麦清队后立刻丢弃未发出的 3 帧合包残留，杜绝旧音帧偷跑 */
                batch_frames = 0u;
                batch_samples = 0u;
                seen_clear_gen = cur_clear_gen;
            }
            bool has_item = false;
            if (xSemaphoreTake(s_vtx_mutex, pdMS_TO_TICKS(20)) == pdTRUE) {
                if (s_vtx_count > 0u) {
                    *s_vtx_cur = s_vtx_ring[s_vtx_head];
                    s_vtx_head = (s_vtx_head + 1u) % BOTBOD_VOICE_TX_QUEUE_CAP;
                    s_vtx_count--;
                    has_item = true;
                }
                xSemaphoreGive(s_vtx_mutex);
            }
            if (!has_item) {
                break;
            }
            if (s_vtx_cur->kind == WS_VTX_BEGIN) {
                batch_frames = 0u;
                batch_samples = 0u;
                send_voice_turn_begin_now();
            } else if (s_vtx_cur->kind == WS_VTX_CANCEL) {
                batch_frames = 0u;
                batch_samples = 0u;
                send_voice_turn_cancel_now("mic_muted");
            } else if (s_vtx_cur->kind == WS_VTX_VS_OPEN) {
                batch_frames = 0u;
                batch_samples = 0u;
                send_voice_session_ctrl_now("open", s_vtx_cur->u.vs.session_id,
                                            s_vtx_cur->u.vs.bot_id, NULL);
            } else if (s_vtx_cur->kind == WS_VTX_VS_BARGE_IN) {
                batch_frames = 0u;
                batch_samples = 0u;
                send_voice_session_ctrl_now("barge_in", s_vtx_cur->u.vs.session_id, NULL,
                                            s_vtx_cur->u.vs.reason);
            } else if (s_vtx_cur->kind == WS_VTX_VS_CLOSE) {
                batch_frames = 0u;
                batch_samples = 0u;
                send_voice_session_ctrl_now("close", s_vtx_cur->u.vs.session_id, NULL,
                                            s_vtx_cur->u.vs.reason);
            } else if (s_vtx_cur->kind == WS_VTX_PCM) {
                bool vs_active_now = atomic_load_explicit(&s_vs_active, memory_order_acquire);
                bool vs_open_now = atomic_load_explicit(&s_vs_open, memory_order_acquire);
                bool vs_gated_now = atomic_load_explicit(&s_vs_echo_gated, memory_order_acquire);
                if (botbod_app_get_mic_muted() ||
                    (vs_active_now && (!vs_open_now || vs_gated_now))) {
                    batch_frames = 0u;
                    batch_samples = 0u;
                    continue;
                }
                size_t target_batch = vs_open_now ? BOTBOD_VOICE_TX_LIVE_BATCH
                                                  : BOTBOD_VOICE_TX_BATCH_FRAMES;
                if (s_vtx_batch_pcm && !s_vtx_cur->eos &&
                    s_vtx_cur->samples == BOTBOD_VOICE_TX_MAX_SAMPLES) {
                    memcpy(s_vtx_batch_pcm + batch_samples, s_vtx_cur->u.pcm,
                           (size_t)s_vtx_cur->samples * sizeof(int16_t));
                    batch_samples += (size_t)s_vtx_cur->samples;
                    batch_frames++;
                    /* 单回合 3 帧(60ms)击碎 Nagle；实时语音通话 2 帧(40ms)对齐下行兼顾低延迟 */
                    if (batch_frames >= target_batch) {
                        send_voice_pcm_now(s_vtx_batch_pcm, batch_samples,
                                           (uint8_t)(batch_frames * 20u), false);
                        batch_frames = 0u;
                        batch_samples = 0u;
                    }
                } else {
                    if (batch_frames > 0u && s_vtx_batch_pcm) {
                        send_voice_pcm_now(s_vtx_batch_pcm, batch_samples,
                                           (uint8_t)(batch_frames * 20u), false);
                        batch_frames = 0u;
                        batch_samples = 0u;
                    }
                    send_voice_pcm_now(s_vtx_cur->u.pcm, (size_t)s_vtx_cur->samples,
                                       20u, s_vtx_cur->eos);
                }
            } else if (s_vtx_cur->kind == WS_VTX_END) {
                /* 停录前无损冲刷尾包（20ms 或 40ms），1 字节不丢 */
                if (batch_frames > 0u && s_vtx_batch_pcm) {
                    send_voice_pcm_now(s_vtx_batch_pcm, batch_samples,
                                       (uint8_t)(batch_frames * 20u), false);
                    batch_frames = 0u;
                    batch_samples = 0u;
                }
                send_voice_turn_end_now();
            }
        }
        if (!botbod_app_is_talking() &&
            !atomic_load_explicit(&s_vs_active, memory_order_acquire) &&
            s_vtx_count == 0u) {
            atomic_store_explicit(&s_vtx_busy, false, memory_order_release);
        }
        audio_telem_drain_once();
    }
}

void botbod_net_begin_voice_turn(void) {
    /* 用户主动按下语音键说话：立即抢话清空残留 AI 播报尾音并上报停声回执 */
    botbod_net_stop_audio_with_receipt(true);
    if (!voice_tx_enqueue(WS_VTX_BEGIN, NULL, 0u, false)) {
        send_voice_turn_begin_now();
    }
}

/* ---------------- PSRAM 下行音频异步播放环形缓冲与独立高优 I2S 任务 ---------------- */

static void stop_audio_playback_internal(bool by_user, bool engage_gate, uint32_t gate_gen) {
    bool had_active = atomic_load_explicit(&s_arx_playing, memory_order_acquire);
    char msg_id[64] = "";
    uint32_t played_samples = 0u;
    uint32_t buffer_ms = 0u;
    uint32_t underruns = 0u;
    uint32_t gen = (uint32_t)atomic_load_explicit(&s_arx_gen, memory_order_acquire);
    uint32_t prebuf_ms = (uint32_t)atomic_load_explicit(&s_arx_prebuf_ms, memory_order_acquire);

    if (s_arx_mutex && xSemaphoreTake(s_arx_mutex, pdMS_TO_TICKS(20)) == pdTRUE) {
        if (s_arx_count > 0u || s_arx_stream_played_samples > 0u) {
            had_active = true;
        }
        net_copy_cstr(msg_id, sizeof(msg_id),
                      s_arx_msg_id[0] ? s_arx_msg_id : s_arx_expected_msg_id);
        played_samples = s_arx_stream_played_samples;
        buffer_ms = (uint32_t)((s_arx_count * 1000u) / BOTBOD_AUDIO_RX_SAMPLE_RATE_HZ);
        underruns = s_arx_stream_underruns;
        s_arx_head = 0u;
        s_arx_tail = 0u;
        s_arx_count = 0u;
        s_arx_eos_seen = false;
        s_arx_last_push_ms = 0ULL;
        s_arx_msg_id[0] = '\0';
        s_arx_expected_msg_id[0] = '\0';
        s_arx_stream_played_samples = 0u;
        s_arx_stream_underruns = 0u;
        s_arx_stream_seq++;
        if (engage_gate) {
            /* 启用停声屏蔽门控并锁定旧流编号与代次，拦截滞后的同回合文本和在途音频帧 */
            botbod_audio_rx_gate_on_user_stop_id(&s_arx_gate, gate_gen, msg_id, now_ms());
        } else {
            botbod_audio_rx_gate_reset(&s_arx_gate);
        }
        xSemaphoreGive(s_arx_mutex);
    }
    atomic_store_explicit(&s_arx_playing, false, memory_order_release);
    atomic_store_explicit(&s_arx_has_audio, false, memory_order_release);
    atomic_store_explicit(&s_arx_rebuffering, false, memory_order_release);
    if (s_arx_sem) {
        xSemaphoreGive(s_arx_sem);
    }

    /* 用户主动抢停时同时上报 audio.played(stopped_by_user=true) 与 turn.cancel，双保险阻断云端续发 */
    if (by_user && had_active) {
        if (msg_id[0] == '\0') {
            snprintf(msg_id, sizeof(msg_id), "stop-%lu-%lu",
                     (unsigned long)gen, (unsigned long)(++s_arx_anon_seq));
        }
        ESP_LOGI(TAG,
                 "用户主动停声清队: msg=%s, gen=%lu, played=%lu(%lums), rem=%lums, underruns=%lu, prebuf=%lums",
                 msg_id, (unsigned long)gen, (unsigned long)played_samples,
                 (unsigned long)(played_samples / 16u), (unsigned long)buffer_ms,
                 (unsigned long)underruns, (unsigned long)prebuf_ms);
        audio_telem_enqueue_played(msg_id, gen, played_samples, buffer_ms,
                                   underruns, true, prebuf_ms);
        send_turn_cancel_for_id(msg_id, "user_interrupt");
    }
}

void botbod_net_stop_audio_with_receipt(bool by_user) {
    uint32_t gen = (uint32_t)atomic_load_explicit(&s_arx_gen, memory_order_acquire);
    stop_audio_playback_internal(by_user, by_user, gen);
}

void botbod_net_stop_audio_playback(void) {
    botbod_net_stop_audio_with_receipt(false);
}

bool botbod_net_is_audio_rx_playing(void) {
    return atomic_load_explicit(&s_arx_playing, memory_order_acquire);
}

uint32_t botbod_net_get_audio_rx_buffered_ms(void) {
    size_t cnt = 0u;
    if (s_arx_mutex && xSemaphoreTake(s_arx_mutex, pdMS_TO_TICKS(5)) == pdTRUE) {
        cnt = s_arx_count;
        xSemaphoreGive(s_arx_mutex);
    }
    return (uint32_t)((cnt * 1000u) / BOTBOD_AUDIO_RX_SAMPLE_RATE_HZ);
}

uint32_t botbod_net_get_audio_prebuf_ms(void) {
    return (uint32_t)atomic_load_explicit(&s_arx_prebuf_ms, memory_order_acquire);
}

bool botbod_net_get_playout_progress(botbod_audio_playout_progress_t *out) {
    if (!out) {
        return false;
    }
    memset(out, 0, sizeof(*out));
    out->playing = atomic_load_explicit(&s_arx_playing, memory_order_acquire);
    out->rebuffering = atomic_load_explicit(&s_arx_rebuffering, memory_order_acquire);
    out->generation = (uint32_t)atomic_load_explicit(&s_arx_gen, memory_order_acquire);
    out->sample_rate_hz = BOTBOD_AUDIO_RX_SAMPLE_RATE_HZ;
    out->prebuf_ms = (uint32_t)atomic_load_explicit(&s_arx_prebuf_ms, memory_order_acquire);
    out->rebuf_ms = (uint32_t)atomic_load_explicit(&s_arx_rebuf_ms, memory_order_acquire);
    out->short_eos_immediate = atomic_load_explicit(&s_arx_short_eos_immediate, memory_order_acquire);
    if (s_arx_mutex && xSemaphoreTake(s_arx_mutex, pdMS_TO_TICKS(5)) == pdTRUE) {
        out->played_samples = s_arx_stream_played_samples;
        out->buffer_ms = (uint32_t)((s_arx_count * 1000u) / BOTBOD_AUDIO_RX_SAMPLE_RATE_HZ);
        out->underruns = s_arx_stream_underruns;
        net_copy_cstr(out->message_id, sizeof(out->message_id), s_arx_msg_id);
        xSemaphoreGive(s_arx_mutex);
        return true;
    }
    return false;
}

static size_t audio_rx_push_16k_samples(const int16_t *pcm16k, size_t samples, bool eos) {
    if (!s_arx_ring || !s_arx_mutex || !s_arx_sem) {
        return 0u;
    }
    size_t written = 0u;
    bool eos_recorded = !eos;
    int retries = 0;
    while (written < samples || !eos_recorded) {
        size_t chunk_written = 0u;
        bool took_lock = false;
        if (xSemaphoreTake(s_arx_mutex, pdMS_TO_TICKS(15)) == pdTRUE) {
            took_lock = true;
            size_t free_slots = BOTBOD_AUDIO_RX_RING_SAMPLES - s_arx_count;
            size_t rem = samples - written;
            size_t take = (rem < free_slots) ? rem : free_slots;
            if (take > 0u) {
                size_t first = BOTBOD_AUDIO_RX_RING_SAMPLES - s_arx_tail;
                if (first > take) {
                    first = take;
                }
                memcpy(s_arx_ring + s_arx_tail, pcm16k + written, first * sizeof(int16_t));
                size_t second = take - first;
                if (second > 0u) {
                    memcpy(s_arx_ring, pcm16k + written + first, second * sizeof(int16_t));
                }
                s_arx_tail = (s_arx_tail + take) % BOTBOD_AUDIO_RX_RING_SAMPLES;
                s_arx_count += take;
                written += take;
                chunk_written = take;
            }
            if (written >= samples && eos) {
                s_arx_eos_seen = true;
                eos_recorded = true;
            }
            s_arx_last_push_ms = now_ms();
            if (take > 0u || s_arx_count > 0u) {
                atomic_store_explicit(&s_arx_playing, true, memory_order_release);
                atomic_store_explicit(&s_arx_has_audio, true, memory_order_release);
            }
            xSemaphoreGive(s_arx_mutex);
            xSemaphoreGive(s_arx_sem);
        }
        if (written >= samples && eos_recorded) {
            break;
        }
        if (chunk_written == 0u || !took_lock) {
            if (++retries > 12) {
                atomic_fetch_add(&s_arx_overflows, 1u);
                if (eos && !eos_recorded && xSemaphoreTake(s_arx_mutex, pdMS_TO_TICKS(10)) == pdTRUE) {
                    s_arx_eos_seen = true;
                    eos_recorded = true;
                    xSemaphoreGive(s_arx_mutex);
                }
                break;
            }
            vTaskDelay(pdMS_TO_TICKS(5));
        }
    }
    return written;
}

static bool audio_rx_enqueue_pcm(const int16_t *pcm,
                                 size_t samples,
                                 uint32_t sample_rate_hz,
                                 bool eos) {
    if (!s_arx_ring || !s_arx_mutex || !s_arx_sem) {
        return false;
    }
    if (!pcm || samples == 0u) {
        if (eos) {
            (void)audio_rx_push_16k_samples(NULL, 0u, true);
        }
        return true;
    }
    if (sample_rate_hz == 0u || sample_rate_hz == 16000u ||
        sample_rate_hz < 4000u || sample_rate_hz > 96000u) {
        (void)audio_rx_push_16k_samples(pcm, samples, eos);
        return true;
    }
    /* 在入队前以无堆分配分块线性重采样至 16000 Hz，保持 I2S 播放线程零算力开销 */
    size_t out_total = (size_t)(((uint64_t)samples * 16000ULL + (sample_rate_hz / 2u)) /
                                (uint64_t)sample_rate_hz);
    if (out_total == 0u) {
        out_total = 1u;
    }
    int16_t tmp[256];
    size_t out_pos = 0u;
    while (out_pos < out_total) {
        size_t chunk = out_total - out_pos;
        if (chunk > 256u) {
            chunk = 256u;
        }
        for (size_t i = 0u; i < chunk; ++i) {
            uint64_t num = (uint64_t)(out_pos + i) * (uint64_t)sample_rate_hz;
            size_t idx0 = (size_t)(num / 16000ULL);
            uint32_t rem = (uint32_t)(num % 16000ULL);
            if (idx0 >= samples) {
                idx0 = samples - 1u;
            }
            size_t idx1 = (idx0 + 1u < samples) ? (idx0 + 1u) : idx0;
            int32_t s0 = pcm[idx0];
            int32_t s1 = pcm[idx1];
            int32_t interp = s0 + (int32_t)(((int64_t)(s1 - s0) * (int64_t)rem) / 16000LL);
            if (interp > 32767) interp = 32767;
            if (interp < -32768) interp = -32768;
            tmp[i] = (int16_t)interp;
        }
        bool last_chunk = (out_pos + chunk >= out_total) && eos;
        (void)audio_rx_push_16k_samples(tmp, chunk, last_chunk);
        out_pos += chunk;
    }
    return true;
}

static void audio_play_task(void *arg) {
    (void)arg;
    static int16_t play_buf[BOTBOD_AUDIO_RX_CHUNK_SAMPLES];
    static const int16_t k_silence[BOTBOD_AUDIO_RX_CHUNK_SAMPLES] = {0};
    bool stream_started = false;
    bool rebuffering = false;
    uint32_t consec_underruns = 0u;
    uint32_t stream_played_samples = 0u;
    uint32_t stream_peak_samples = 0u;
    uint32_t stream_underruns = 0u;
    uint32_t local_stream_seq = 0u;
    uint64_t last_progress_ms = 0ULL;
    bool last_progress_rebuf = false;

    while (1) {
        size_t avail = 0u;
        bool eos = false;
        uint64_t last_push = 0ULL;
        uint32_t cur_seq = local_stream_seq;
        char cur_msg_id[64] = "";

        if (s_arx_mutex && xSemaphoreTake(s_arx_mutex, pdMS_TO_TICKS(20)) == pdTRUE) {
            cur_seq = s_arx_stream_seq;
            avail = s_arx_count;
            eos = s_arx_eos_seen;
            last_push = s_arx_last_push_ms;
            net_copy_cstr(cur_msg_id, sizeof(cur_msg_id), s_arx_msg_id);
            if (cur_seq == local_stream_seq && avail > stream_peak_samples) {
                stream_peak_samples = (uint32_t)avail;
            }
            xSemaphoreGive(s_arx_mutex);
        }

        /* 若外部已主动停声清空队列，立刻同步冲刷 I2S DMA 并重置本地时钟，严禁重复上报 audio.played */
        if (cur_seq != local_stream_seq) {
            if (stream_started) {
                (void)botbod_board_audio_write(k_silence, BOTBOD_AUDIO_RX_CHUNK_SAMPLES);
                (void)botbod_board_audio_write(k_silence, BOTBOD_AUDIO_RX_CHUNK_SAMPLES);
            }
            stream_started = false;
            rebuffering = false;
            consec_underruns = 0u;
            stream_played_samples = 0u;
            stream_peak_samples = 0u;
            stream_underruns = 0u;
            last_progress_ms = 0ULL;
            last_progress_rebuf = false;
            local_stream_seq = cur_seq;
            atomic_store_explicit(&s_arx_rebuffering, false, memory_order_release);
            if (avail == 0u) {
                atomic_store_explicit(&s_arx_playing, false, memory_order_release);
                atomic_store_explicit(&s_arx_has_audio, false, memory_order_release);
                (void)xSemaphoreTake(s_arx_sem, pdMS_TO_TICKS(80));
                continue;
            }
        }

        if (!stream_started) {
            if (avail == 0u) {
                if (eos && s_arx_mutex && xSemaphoreTake(s_arx_mutex, pdMS_TO_TICKS(10)) == pdTRUE) {
                    if (s_arx_count == 0u) {
                        /* 单独到达的空载荷 EOS 尾帧不触发空播或虚假播放回执 */
                        s_arx_eos_seen = false;
                        s_arx_last_push_ms = 0ULL;
                    }
                    xSemaphoreGive(s_arx_mutex);
                }
                atomic_store_explicit(&s_arx_playing, false, memory_order_release);
                atomic_store_explicit(&s_arx_has_audio, false, memory_order_release);
                atomic_store_explicit(&s_arx_rebuffering, false, memory_order_release);
                (void)xSemaphoreTake(s_arx_sem, pdMS_TO_TICKS(80));
                continue;
            }
            /* 自适应预缓冲水线（120/240/560 ms，默认 240 ms；再蓄水默认 180 ms；短句收到 EOS 立即起播，超时 750 ms 兜底放行） */
            botbod_audio_prebuf_cfg_t cfg = {
                .prebuf_ms = (uint32_t)atomic_load_explicit(&s_arx_prebuf_ms, memory_order_acquire),
                .rebuf_ms = (uint32_t)atomic_load_explicit(&s_arx_rebuf_ms, memory_order_acquire),
                .short_eos_immediate = atomic_load_explicit(&s_arx_short_eos_immediate, memory_order_acquire),
                .generation = (uint32_t)atomic_load_explicit(&s_arx_gen, memory_order_acquire),
            };
            uint64_t t_now = now_ms();
            uint64_t age_ms = (last_push > 0ULL && t_now >= last_push) ? (t_now - last_push) : 0ULL;
            /* 实时语音通话无句末 EOS：若短回复（如“好”“嗯”）停包满 200 ms，立即起播免等 750 ms */
            bool vs_short_ready = (atomic_load_explicit(&s_vs_active, memory_order_acquire) &&
                                   !rebuffering && avail > 0u && age_ms >= 200ULL);
            if (!vs_short_ready &&
                !botbod_audio_should_start_playout(avail, rebuffering, eos, age_ms,
                                                   BOTBOD_AUDIO_RX_SAMPLE_RATE_HZ, &cfg)) {
                if (rebuffering && cur_msg_id[0] != '\0' &&
                    (!last_progress_rebuf || t_now - last_progress_ms >= BOTBOD_AUDIO_RX_PROGRESS_INTERVAL_MS)) {
                    last_progress_ms = t_now;
                    last_progress_rebuf = true;
                    uint32_t buf_ms = (uint32_t)((avail * 1000u) / BOTBOD_AUDIO_RX_SAMPLE_RATE_HZ);
                    audio_telem_enqueue_progress(cur_msg_id, cfg.generation,
                                                 stream_played_samples, buf_ms,
                                                 stream_underruns, "rebuffering");
                }
                (void)xSemaphoreTake(s_arx_sem, pdMS_TO_TICKS(15));
                continue;
            }
            stream_started = true;
            rebuffering = false;
            last_progress_rebuf = false;
            consec_underruns = 0u;
            atomic_store_explicit(&s_arx_playing, true, memory_order_release);
            atomic_store_explicit(&s_arx_rebuffering, false, memory_order_release);
            if (!botbod_ui_has_approval() && botbod_app_get_mood() != 4u) {
                botbod_app_set_mood(3u);
            }
        }

        size_t take = 0u;
        size_t remain_after = 0u;
        bool finished = false;
        bool seq_preempted = false;
        if (s_arx_mutex && xSemaphoreTake(s_arx_mutex, pdMS_TO_TICKS(20)) == pdTRUE) {
            if (s_arx_stream_seq != local_stream_seq) {
                seq_preempted = true;
            } else if (s_arx_count > 0u) {
                if (s_arx_count > stream_peak_samples) {
                    stream_peak_samples = (uint32_t)s_arx_count;
                }
                take = (s_arx_count < BOTBOD_AUDIO_RX_CHUNK_SAMPLES)
                           ? s_arx_count
                           : BOTBOD_AUDIO_RX_CHUNK_SAMPLES;
                size_t first = BOTBOD_AUDIO_RX_RING_SAMPLES - s_arx_head;
                if (first > take) {
                    first = take;
                }
                memcpy(play_buf, s_arx_ring + s_arx_head, first * sizeof(int16_t));
                size_t second = take - first;
                if (second > 0u) {
                    memcpy(play_buf + first, s_arx_ring, second * sizeof(int16_t));
                }
                s_arx_head = (s_arx_head + take) % BOTBOD_AUDIO_RX_RING_SAMPLES;
                s_arx_count -= take;
                remain_after = s_arx_count;
                atomic_store_explicit(&s_arx_has_audio, remain_after > 0u, memory_order_release);
                net_copy_cstr(cur_msg_id, sizeof(cur_msg_id), s_arx_msg_id);
                if (take < BOTBOD_AUDIO_RX_CHUNK_SAMPLES) {
                    memset(play_buf + take, 0,
                           (BOTBOD_AUDIO_RX_CHUNK_SAMPLES - take) * sizeof(int16_t));
                }
            } else {
                atomic_store_explicit(&s_arx_has_audio, false, memory_order_release);
                eos = s_arx_eos_seen;
                last_push = s_arx_last_push_ms;
                uint64_t idle_ms = (last_push > 0ULL && now_ms() >= last_push) ? (now_ms() - last_push) : 0ULL;
                /* 实时语音通话各轮回复间网关不发 eos=true，以短静默窗（LAN 300ms / WAN 420ms）精准判定本轮播完 */
                bool vs_now = atomic_load_explicit(&s_vs_active, memory_order_acquire);
                uint64_t finish_idle_ms = vs_now
                                              ? (atomic_load_explicit(&s_ws_is_wan, memory_order_acquire) ? 420ULL : 300ULL)
                                              : 2400ULL;
                if (eos || idle_ms >= finish_idle_ms) {
                    s_arx_eos_seen = false;
                    s_arx_last_push_ms = 0ULL;
                    finished = true;
                }
            }
            xSemaphoreGive(s_arx_mutex);
        }

        if (seq_preempted) {
            continue;
        }

        if (take > 0u) {
            consec_underruns = 0u;
            (void)botbod_board_audio_write(play_buf, BOTBOD_AUDIO_RX_CHUNK_SAMPLES);
            stream_played_samples += (uint32_t)take;
            bool same_stream = true;
            if (s_arx_mutex && xSemaphoreTake(s_arx_mutex, pdMS_TO_TICKS(10)) == pdTRUE) {
                if (s_arx_stream_seq == local_stream_seq) {
                    s_arx_stream_played_samples = stream_played_samples;
                    s_arx_stream_underruns = stream_underruns;
                    remain_after = s_arx_count;
                    net_copy_cstr(cur_msg_id, sizeof(cur_msg_id), s_arx_msg_id);
                } else {
                    same_stream = false;
                }
                xSemaphoreGive(s_arx_mutex);
            }
            if (same_stream && cur_msg_id[0] != '\0' &&
                !atomic_load_explicit(&s_vs_active, memory_order_acquire)) {
                uint64_t t_now = now_ms();
                if (last_progress_ms == 0ULL ||
                    t_now - last_progress_ms >= BOTBOD_AUDIO_RX_PROGRESS_INTERVAL_MS) {
                    last_progress_ms = t_now;
                    last_progress_rebuf = false;
                    uint32_t buf_ms = (uint32_t)((remain_after * 1000u) / BOTBOD_AUDIO_RX_SAMPLE_RATE_HZ);
                    uint32_t cur_gen = (uint32_t)atomic_load_explicit(&s_arx_gen, memory_order_acquire);
                    audio_telem_enqueue_progress(cur_msg_id, cur_gen,
                                                 stream_played_samples, buf_ms,
                                                 stream_underruns, "playing");
                }
            }
            continue;
        }

        if (finished) {
            /* 播报完全结束：补写 40 ms 静音冲刷 I2S DMA 尾音，消除收尾咔哒声后再退出说话态并上报回执 */
            char played_msg_id[64] = "";
            bool report_normal_finish = false;
            if (s_arx_mutex && xSemaphoreTake(s_arx_mutex, pdMS_TO_TICKS(10)) == pdTRUE) {
                if (s_arx_stream_seq == local_stream_seq) {
                    net_copy_cstr(played_msg_id, sizeof(played_msg_id), s_arx_msg_id);
                    s_arx_msg_id[0] = '\0';
                    s_arx_stream_played_samples = 0u;
                    s_arx_stream_underruns = 0u;
                    s_arx_stream_seq++;
                    local_stream_seq = s_arx_stream_seq;
                    report_normal_finish = true;
                }
                xSemaphoreGive(s_arx_mutex);
            }
            (void)botbod_board_audio_write(k_silence, BOTBOD_AUDIO_RX_CHUNK_SAMPLES);
            (void)botbod_board_audio_write(k_silence, BOTBOD_AUDIO_RX_CHUNK_SAMPLES);
            uint32_t final_samples = stream_played_samples;
            uint32_t final_underruns = stream_underruns;
            uint32_t final_gen = (uint32_t)atomic_load_explicit(&s_arx_gen, memory_order_acquire);
            uint32_t final_prebuf = (uint32_t)atomic_load_explicit(&s_arx_prebuf_ms, memory_order_acquire);
            ESP_LOGI(TAG, "下行播报结束: played=%lums, peak_buf=%lums, underruns=%lu, prebuf=%lums, gen=%lu, msg=%s",
                     (unsigned long)(final_samples / 16u),
                     (unsigned long)(stream_peak_samples / 16u),
                     (unsigned long)final_underruns,
                     (unsigned long)final_prebuf,
                     (unsigned long)final_gen,
                     played_msg_id[0] ? played_msg_id : "-");
            stream_started = false;
            rebuffering = false;
            consec_underruns = 0u;
            stream_played_samples = 0u;
            stream_peak_samples = 0u;
            stream_underruns = 0u;
            last_progress_ms = 0ULL;
            last_progress_rebuf = false;
            atomic_store_explicit(&s_arx_playing, false, memory_order_release);
            atomic_store_explicit(&s_arx_has_audio, false, memory_order_release);
            atomic_store_explicit(&s_arx_rebuffering, false, memory_order_release);
            if (!botbod_ui_has_approval() && botbod_app_get_mood() == 3u) {
                /* 实时语音通话中播完本轮直接回到聆听态(1)，单回合则归回待机态(0) */
                botbod_app_set_mood(
                    atomic_load_explicit(&s_vs_active, memory_order_acquire) ? 1u : 0u);
            }
            if (report_normal_finish && final_samples > 0u && played_msg_id[0] != '\0' &&
                !atomic_load_explicit(&s_vs_active, memory_order_acquire)) {
                audio_telem_enqueue_played(played_msg_id, final_gen, final_samples, 0u,
                                           final_underruns, false, final_prebuf);
            }
            continue;
        }

        /* 瞬时欠载：实时通话模式等待本轮尾静判定期间不误抬 prebuf 也不跳过收尾；单回合模式沿用动态再蓄水升档 */
        if (atomic_load_explicit(&s_vs_active, memory_order_acquire)) {
            if (xSemaphoreTake(s_arx_sem, pdMS_TO_TICKS(20)) != pdTRUE) {
                (void)botbod_board_audio_write(k_silence, BOTBOD_AUDIO_RX_CHUNK_SAMPLES);
            }
            continue;
        }
        atomic_fetch_add(&s_arx_underruns, 1u);
        stream_underruns++;
        consec_underruns++;
        if (s_arx_mutex && xSemaphoreTake(s_arx_mutex, pdMS_TO_TICKS(5)) == pdTRUE) {
            if (s_arx_stream_seq == local_stream_seq) {
                s_arx_stream_underruns = stream_underruns;
                net_copy_cstr(cur_msg_id, sizeof(cur_msg_id), s_arx_msg_id);
            }
            xSemaphoreGive(s_arx_mutex);
        }
        if (consec_underruns >= 3u && !eos) {
            (void)botbod_board_audio_write(k_silence, BOTBOD_AUDIO_RX_CHUNK_SAMPLES);
            stream_started = false;
            rebuffering = true;
            consec_underruns = 0u;
            atomic_store_explicit(&s_arx_rebuffering, true, memory_order_release);
            /* 本地自主抗抖升档：即使旧中枢永不下发 audio.config，连续欠载后也原地抬高预缓冲与再蓄水水线 */
            botbod_audio_prebuf_cfg_t esc_cfg = {
                .prebuf_ms = (uint32_t)atomic_load_explicit(&s_arx_prebuf_ms, memory_order_acquire),
                .rebuf_ms = (uint32_t)atomic_load_explicit(&s_arx_rebuf_ms, memory_order_acquire),
                .short_eos_immediate = atomic_load_explicit(&s_arx_short_eos_immediate, memory_order_acquire),
                .generation = (uint32_t)atomic_load_explicit(&s_arx_gen, memory_order_acquire),
            };
            if (botbod_audio_escalate_on_underrun(&esc_cfg)) {
                atomic_store_explicit(&s_arx_prebuf_ms, esc_cfg.prebuf_ms, memory_order_release);
                atomic_store_explicit(&s_arx_rebuf_ms, esc_cfg.rebuf_ms, memory_order_release);
                ESP_LOGI(TAG, "检测到连续欠载，本地自主升档音频缓冲 (prebuf=%lums, rebuf=%lums, underruns=%lu)",
                         (unsigned long)esc_cfg.prebuf_ms, (unsigned long)esc_cfg.rebuf_ms,
                         (unsigned long)stream_underruns);
            }
            if (cur_msg_id[0] != '\0') {
                uint64_t t_now = now_ms();
                last_progress_ms = t_now;
                last_progress_rebuf = true;
                uint32_t cur_gen = (uint32_t)atomic_load_explicit(&s_arx_gen, memory_order_acquire);
                audio_telem_enqueue_progress(cur_msg_id, cur_gen,
                                             stream_played_samples, 0u,
                                             stream_underruns, "rebuffering");
            }
            continue;
        }
        if (xSemaphoreTake(s_arx_sem, pdMS_TO_TICKS(10)) != pdTRUE) {
            (void)botbod_board_audio_write(k_silence, BOTBOD_AUDIO_RX_CHUNK_SAMPLES);
        }
    }
}

void botbod_net_push_voice_pcm(const int16_t *pcm, size_t samples, bool eos) {
    if (botbod_app_get_mic_muted()) {
        return;
    }
    if (!eos && (!pcm || samples == 0u)) {
        return;
    }
    if (!voice_tx_enqueue(WS_VTX_PCM, pcm, samples, eos)) {
        send_voice_pcm_now(pcm, samples, 20u, eos);
    }
}

void botbod_net_end_voice_turn(void) {
    if (!voice_tx_enqueue(WS_VTX_END, NULL, 0u, true)) {
        send_voice_turn_end_now();
    }
}

void botbod_net_clear_voice_tx_queue(void) {
    /* 关麦或打断时立刻清空待发上行音频帧、冲掉合包残余并通知中枢取消在途回合或关闭实时通话 */
    if (botbod_net_is_voice_session_active()) {
        botbod_net_close_voice_session("mic_muted");
        return;
    }
    atomic_fetch_add_explicit(&s_vtx_clear_gen, 1u, memory_order_release);
    if (s_vtx_mutex && xSemaphoreTake(s_vtx_mutex, pdMS_TO_TICKS(20)) == pdTRUE) {
        s_vtx_head = 0u;
        s_vtx_tail = 0u;
        s_vtx_count = 0u;
        atomic_store_explicit(&s_vtx_busy, false, memory_order_release);
        xSemaphoreGive(s_vtx_mutex);
    }
    if (!voice_tx_enqueue(WS_VTX_CANCEL, NULL, 0u, false)) {
        atomic_store(&s_voice_turn_reset_pending, true);
    }
}

/* ---------------- voice.session 全双工实时语音通话控制面与防回声/打断接线 ---------------- */

static void vs_lock(void) {
    if (!s_vs_mutex) {
        s_vs_mutex = xSemaphoreCreateMutexStatic(&s_vs_mutex_buf);
    }
    if (s_vs_mutex) {
        xSemaphoreTake(s_vs_mutex, portMAX_DELAY);
    }
}

static void vs_unlock(void) {
    if (s_vs_mutex) {
        xSemaphoreGive(s_vs_mutex);
    }
}

static void vs_sync_atomics_locked(void) {
    atomic_store_explicit(&s_vs_active, s_vs_sm.state != BOTBOD_VS_IDLE, memory_order_release);
    atomic_store_explicit(&s_vs_open, s_vs_sm.state == BOTBOD_VS_ACTIVE, memory_order_release);
    atomic_store_explicit(&s_vs_echo_gated,
                          s_vs_sm.state == BOTBOD_VS_ACTIVE && s_vs_sm.echo_gated_now,
                          memory_order_release);
}

static bool apply_pending_vs_reset_locked(void) {
    bool was_active = false;
    if (atomic_exchange_explicit(&s_vs_reset_pending, false, memory_order_acq_rel)) {
        was_active = (s_vs_sm.state != BOTBOD_VS_IDLE);
        bool clear_rej =
            atomic_exchange_explicit(&s_vs_clear_rejected_pending, false, memory_order_acq_rel);
        botbod_vs_reset(&s_vs_sm, clear_rej);
        vs_sync_atomics_locked();
        if (s_vs_prebuf_overridden) {
            atomic_store_explicit(&s_arx_prebuf_ms, s_vs_saved_prebuf_ms, memory_order_release);
            atomic_store_explicit(&s_arx_rebuf_ms, s_vs_saved_rebuf_ms, memory_order_release);
            s_vs_prebuf_overridden = false;
        }
    }
    return was_active;
}

static void vs_apply_low_latency_prebuf_locked(void) {
    if (!s_vs_prebuf_overridden) {
        s_vs_saved_prebuf_ms = (uint32_t)atomic_load_explicit(&s_arx_prebuf_ms, memory_order_acquire);
        s_vs_saved_rebuf_ms = (uint32_t)atomic_load_explicit(&s_arx_rebuf_ms, memory_order_acquire);
        s_vs_prebuf_overridden = true;
    }
    bool is_wan = atomic_load_explicit(&s_ws_is_wan, memory_order_acquire);
    uint32_t live_pre = is_wan ? 240u : 120u;
    uint32_t live_re = is_wan ? 160u : 100u;
    atomic_store_explicit(&s_arx_prebuf_ms, live_pre, memory_order_release);
    atomic_store_explicit(&s_arx_rebuf_ms, live_re, memory_order_release);
}

static void vs_restore_default_prebuf_locked(void) {
    if (s_vs_prebuf_overridden) {
        atomic_store_explicit(&s_arx_prebuf_ms, s_vs_saved_prebuf_ms, memory_order_release);
        atomic_store_explicit(&s_arx_rebuf_ms, s_vs_saved_rebuf_ms, memory_order_release);
        s_vs_prebuf_overridden = false;
    }
}

static void stop_audio_playback_for_voice_session(bool engage_legacy_gate) {
    uint32_t gen = (uint32_t)atomic_load_explicit(&s_arx_gen, memory_order_acquire);
    /* 实时通话模式专用秒停清队：不误发单回合 turn.cancel 或 audio.played */
    stop_audio_playback_internal(false, engage_legacy_gate, gen);
    botbod_board_clear_speaker_recent();
}

bool botbod_net_can_start_voice_session(void) {
    bool ws_ok = atomic_load_explicit(&s_ws_connected, memory_order_acquire);
    bool bot_rt = botbod_ui_active_bot_supports_realtime_voice();
    vs_lock();
    apply_pending_vs_reset_locked();
    bool ok = botbod_vs_can_start(&s_vs_sm, ws_ok, bot_rt);
    vs_unlock();
    return ok;
}

bool botbod_net_is_voice_session_active(void) {
    return atomic_load_explicit(&s_vs_active, memory_order_acquire);
}

bool botbod_net_is_voice_session_open(void) {
    return atomic_load_explicit(&s_vs_open, memory_order_acquire);
}

bool botbod_net_is_voice_session_echo_gated(void) {
    return atomic_load_explicit(&s_vs_echo_gated, memory_order_acquire);
}

botbod_pwr_home_action_t botbod_net_decide_home_pwr_action(bool turn_talking, bool mic_muted) {
    bool ws_ok = atomic_load_explicit(&s_ws_connected, memory_order_acquire);
    bool bot_rt = botbod_ui_active_bot_supports_realtime_voice();
    bool rx_playing = botbod_net_is_audio_rx_playing();
    bool rx_has_audio = atomic_load_explicit(&s_arx_has_audio, memory_order_acquire);
    vs_lock();
    apply_pending_vs_reset_locked();
    /* 实时通话活跃期：若队列已排空且 280 ms 防回声消散尾窗已结束（系统已恢复聆听推流），
     * 即使公网静默判定窗尚未满 420 ms 也不再误判为播报态打断，直接执行优雅挂断 */
    bool eff_rx_playing =
        (s_vs_sm.state == BOTBOD_VS_ACTIVE)
            ? (rx_playing && (rx_has_audio || s_vs_sm.echo_gated_now))
            : rx_playing;
    botbod_pwr_home_action_t act = botbod_vs_decide_home_pwr_action(
        &s_vs_sm, turn_talking, eff_rx_playing, ws_ok, bot_rt, mic_muted);
    vs_unlock();
    return act;
}

bool botbod_net_open_voice_session(void) {
    if (!atomic_load_explicit(&s_ws_connected, memory_order_acquire) || botbod_app_get_mic_muted()) {
        return false;
    }
    /* 进入实时语音通话前立刻清掉残留单回合播报尾音并保留旧流停声门控，直到 opened 建连后再解锁 */
    botbod_net_stop_audio_with_receipt(true);
    botbod_board_clear_speaker_recent();

    char bot_id[BOTBOD_BOT_ID_MAX + 1] = "";
    (void)botbod_ui_get_active_bot(bot_id, sizeof(bot_id), NULL, 0);
    char sid[BOTBOD_VS_SESSION_ID_MAX] = "";

    vs_lock();
    apply_pending_vs_reset_locked();
    bool ok = botbod_vs_begin_open(&s_vs_sm, bot_id, now_ms(), sid, sizeof(sid));
    if (ok) {
        vs_sync_atomics_locked();
    }
    vs_unlock();

    if (!ok) {
        return false;
    }
    if (!voice_tx_enqueue_vs(WS_VTX_VS_OPEN, sid, bot_id, NULL, true)) {
        send_voice_session_ctrl_now("open", sid, bot_id, NULL);
    }
    ESP_LOGI(TAG, "发起实时语音通话 voice.session(open) (sid=%s, bot=%s)",
             sid, bot_id[0] ? bot_id : "-");
    return true;
}

bool botbod_net_barge_in_voice_session(const char *reason) {
    const char *safe_reason = (reason && reason[0]) ? reason : "button_barge_in";
    char sid[BOTBOD_VS_SESSION_ID_MAX] = "";
    bool ok = false;

    vs_lock();
    apply_pending_vs_reset_locked();
    ok = botbod_vs_trigger_local_barge_in(&s_vs_sm, now_ms(), sid, sizeof(sid));
    if (ok) {
        vs_sync_atomics_locked();
    }
    vs_unlock();

    if (!ok) {
        return false;
    }
    /* 1. 瞬间本地停声清队 + 清除扬声器近期发声时间戳（不误发单回合 turn.cancel） */
    stop_audio_playback_for_voice_session(false);
    /* 2. 清除积压的旧上行 PCM 帧并高优直发 voice.session(barge_in) */
    if (!voice_tx_enqueue_vs(WS_VTX_VS_BARGE_IN, sid, NULL, safe_reason, true)) {
        send_voice_session_ctrl_now("barge_in", sid, NULL, safe_reason);
    }
    ESP_LOGI(TAG, "已触发实时语音按键瞬时打断 (sid=%s, reason=%s)", sid, safe_reason);
    return true;
}

void botbod_net_close_voice_session(const char *reason) {
    const char *safe_reason = (reason && reason[0]) ? reason : "user_hangup";
    char sid[BOTBOD_VS_SESSION_ID_MAX] = "";
    bool had_session = false;

    vs_lock();
    apply_pending_vs_reset_locked();
    had_session = botbod_vs_close(&s_vs_sm, sid, sizeof(sid));
    vs_restore_default_prebuf_locked();
    vs_sync_atomics_locked();
    vs_unlock();

    if (!had_session) {
        return;
    }
    /* 挂断时立即停播并开启常规旧帧屏蔽门控，吃掉挂断前在途滞后下行尾包 */
    stop_audio_playback_for_voice_session(true);
    if (!voice_tx_enqueue_vs(WS_VTX_VS_CLOSE, sid, NULL, safe_reason, true)) {
        send_voice_session_ctrl_now("close", sid, NULL, safe_reason);
    }
    ESP_LOGI(TAG, "已挂断实时语音通话 voice.session(close) (sid=%s, reason=%s)",
             sid, safe_reason);
}

bool botbod_net_voice_session_eval_uplink(bool *out_echo_gated) {
    bool rx_queued = atomic_load_explicit(&s_arx_has_audio, memory_order_acquire);
    int64_t last_spk_ms = botbod_board_get_last_speaker_write_ms();
    bool spk_enabled = botbod_board_get_speaker_enabled();
    int vol_pct = botbod_board_get_volume();
    bool prev_gated = atomic_load_explicit(&s_vs_echo_gated, memory_order_acquire);

    vs_lock();
    (void)apply_pending_vs_reset_locked();
    bool allow = botbod_vs_eval_uplink_echo_gate(
        &s_vs_sm, rx_queued, last_spk_ms, spk_enabled, vol_pct, now_ms());
    bool cur_gated = (s_vs_sm.state == BOTBOD_VS_ACTIVE && s_vs_sm.echo_gated_now);
    vs_sync_atomics_locked();
    vs_unlock();

    if (!prev_gated && cur_gated) {
        /* 刚进入播报防回声门控：立刻剔除上行队列中残留的旧 PCM 帧，防止首帧回声滞后偷跑 */
        voice_tx_purge_pending_pcm();
    }
    if (out_echo_gated) {
        *out_echo_gated = cur_gated;
    }
    return allow;
}

void botbod_net_voice_session_poll_timeout(void) {
    bool timed_out = false;
    bool was_opening = false;
    bool dropped_by_disconnect = false;
    char sid[BOTBOD_VS_SESSION_ID_MAX] = "";

    vs_lock();
    if (apply_pending_vs_reset_locked()) {
        dropped_by_disconnect = true;
    }
    if (s_vs_sm.state != BOTBOD_VS_IDLE) {
        if (!atomic_load_explicit(&s_ws_connected, memory_order_acquire)) {
            (void)botbod_vs_close(&s_vs_sm, sid, sizeof(sid));
            vs_restore_default_prebuf_locked();
            vs_sync_atomics_locked();
            dropped_by_disconnect = true;
        } else if (botbod_vs_check_timeout(&s_vs_sm, now_ms(), &was_opening)) {
            (void)botbod_vs_close(&s_vs_sm, sid, sizeof(sid));
            vs_restore_default_prebuf_locked();
            vs_sync_atomics_locked();
            timed_out = true;
        }
    }
    vs_unlock();

    if (dropped_by_disconnect) {
        voice_tx_purge_pending_pcm();
        if (!botbod_ui_has_approval() && botbod_app_get_mood() == 1u) {
            botbod_app_set_mood(0u);
        }
        botbod_ui_show_toast(bb_tr(BB_STR_TOAST_LIVE_VOICE_OFF));
        ESP_LOGW(TAG, "实时语音通话因网络连接断开已自动挂断 (sid=%s)",
                 sid[0] ? sid : "-");
        return;
    }

    if (!timed_out) {
        return;
    }
    stop_audio_playback_for_voice_session(true);
    if (sid[0] != '\0' && atomic_load_explicit(&s_ws_connected, memory_order_acquire)) {
        const char *rsn = was_opening ? "open_timeout" : "max_duration_timeout";
        if (!voice_tx_enqueue_vs(WS_VTX_VS_CLOSE, sid, NULL, rsn, true)) {
            send_voice_session_ctrl_now("close", sid, NULL, rsn);
        }
    }
    if (!botbod_ui_has_approval() && botbod_app_get_mood() != 4u) {
        botbod_app_set_mood(0u);
    }
    if (was_opening) {
        botbod_ui_show_toast(bb_tr(BB_STR_ERR_HUB_GENERIC));
        ESP_LOGW(TAG, "实时语音握手超时（5s 未收到 opened），已自动退回待机 (sid=%s)",
                 sid[0] ? sid : "-");
    } else {
        botbod_ui_show_toast(bb_tr(BB_STR_TOAST_LIVE_VOICE_OFF));
        ESP_LOGW(TAG, "实时语音通话已达安全时长上限或连接断开，已自动结束 (sid=%s)",
                 sid[0] ? sid : "-");
    }
}

bool botbod_net_handle_voice_serial_cmd(const char *line, char *reply_buf, size_t reply_cap) {
    if (!line || !reply_buf || reply_cap == 0u) {
        return false;
    }
    if (strcmp(line, ">voice_status") != 0) {
        return false;
    }
    botbod_voice_session_sm_t snap;
    memset(&snap, 0, sizeof(snap));
    vs_lock();
    apply_pending_vs_reset_locked();
    snap = s_vs_sm;
    vs_unlock();

    const char *st_str = (snap.state == BOTBOD_VS_ACTIVE)
                             ? "active"
                             : ((snap.state == BOTBOD_VS_OPENING) ? "opening" : "idle");
    char active_bot[BOTBOD_BOT_ID_MAX + 1] = "";
    (void)botbod_ui_get_active_bot(active_bot, sizeof(active_bot), NULL, 0);
    bool bot_rt = botbod_ui_active_bot_supports_realtime_voice();
    bool rx_play = botbod_net_is_audio_rx_playing();
    snprintf(reply_buf, reply_cap,
             "@voice_status {\"state\":\"%s\",\"sid\":\"%s\",\"bot\":\"%s\","
             "\"bot_rt\":%s,\"hub_rejected\":%s,\"echo_gated\":%s,"
             "\"barge_ack_wait\":%s,\"echo_drop\":%lu,\"up_frames\":%lu,"
             "\"barge_local\":%lu,\"barge_up\":%lu,\"rx_barge_drop\":%lu,"
             "\"rx_playing\":%s,\"prebuf_ms\":%lu}",
             st_str,
             snap.session_id,
             snap.bot_id[0] ? snap.bot_id : active_bot,
             bot_rt ? "true" : "false",
             snap.hub_rejected ? "true" : "false",
             snap.echo_gated_now ? "true" : "false",
             snap.awaiting_barge_ack ? "true" : "false",
             (unsigned long)snap.echo_gated_frames,
             (unsigned long)snap.uplink_sent_frames,
             (unsigned long)snap.barge_in_count,
             (unsigned long)snap.upstream_barge_count,
             (unsigned long)snap.rx_dropped_barge_frames,
             rx_play ? "true" : "false",
             (unsigned long)botbod_net_get_audio_prebuf_ms());
    return true;
}

static void send_device_result(const char *invoke_id, bool ok,
                               const char *payload_json,
                               const char *err_code, const char *err_msg) {
    if (!invoke_id) {
        return;
    }
    ws_detached_tx_t tx = {0};
    net_tx_lock();
    if (s_tx_env && s_bbp_ctx) {
        uint64_t seq = 0;
        bbp_client_alloc_seq(s_bbp_ctx, &seq);
        bbp_envelope_init(s_tx_env, BBP_MSG_DEVICE_RESULT);
        snprintf(s_tx_env->id, sizeof(s_tx_env->id), "dr-%llu", (unsigned long long)seq);
        s_tx_env->ts = now_ms();
        s_tx_env->seq = seq;
        net_copy_cstr(s_tx_env->payload.device_result.invoke_id,
                      sizeof(s_tx_env->payload.device_result.invoke_id), invoke_id);
        s_tx_env->payload.device_result.ok = ok;
        if (ok && payload_json) {
            s_tx_env->payload.device_result.has_payload = true;
            net_copy_cstr(s_tx_env->payload.device_result.payload_json,
                          sizeof(s_tx_env->payload.device_result.payload_json), payload_json);
        } else if (!ok) {
            s_tx_env->payload.device_result.has_error = true;
            net_copy_cstr(s_tx_env->payload.device_result.error.code,
                          sizeof(s_tx_env->payload.device_result.error.code),
                          err_code ? err_code : "DEVICE_COMMAND_FAILED");
            net_copy_cstr(s_tx_env->payload.device_result.error.message,
                          sizeof(s_tx_env->payload.device_result.error.message),
                          err_msg ? err_msg : "远端设备调用失败");
        }
        ws_tx_prepare_envelope_locked(&tx, s_tx_env);
    }
    net_tx_unlock();
    ws_tx_commit_text(&tx, BOTBOD_WS_SEND_TEXT_TIMEOUT_MS);
}

static void handle_device_invoke(const bbp_device_invoke_t *inv) {
    if (!inv || !inv->invoke_id[0]) {
        return;
    }
    cJSON *args = inv->params_json[0] ? cJSON_Parse(inv->params_json) : NULL;
    bool ok = false;
    char res_json[384] = "{\"ok\":true}";
    const char *err_code = "UNSUPPORTED_COMMAND";
    const char *err_msg = "未支持的设备指令";

    if (strcmp(inv->command, "device.set_settings") == 0 ||
        strcmp(inv->command, "set_settings") == 0) {
        if (!args || !cJSON_IsObject(args)) {
            err_code = "INVALID_ARGS";
            err_msg = "device.set_settings 缺少有效 JSON 对象参数";
        } else {
            const cJSON *j_br = cJSON_GetObjectItemCaseSensitive(args, "brightness");
            const cJSON *j_slp = cJSON_GetObjectItemCaseSensitive(args, "sleep");
            const cJSON *j_vol = cJSON_GetObjectItemCaseSensitive(args, "volume");
            const cJSON *j_spk = cJSON_GetObjectItemCaseSensitive(args, "speaker");
            const cJSON *j_mg = cJSON_GetObjectItemCaseSensitive(args, "mic_gain");
            const cJSON *j_mm = cJSON_GetObjectItemCaseSensitive(args, "mic_muted");
            const cJSON *j_av = cJSON_GetObjectItemCaseSensitive(args, "avatar_pack");
            const cJSON *j_dnd = cJSON_GetObjectItemCaseSensitive(args, "dnd");
            const cJSON *j_lang = cJSON_GetObjectItemCaseSensitive(args, "lang");
            if (cJSON_IsNumber(j_br)) botbod_app_apply_setting_brightness((int)j_br->valuedouble);
            if (cJSON_IsNumber(j_slp)) botbod_app_apply_setting_sleep((int)j_slp->valuedouble);
            if (cJSON_IsNumber(j_vol)) botbod_app_apply_setting_volume((int)j_vol->valuedouble);
            if (cJSON_IsBool(j_spk)) botbod_app_apply_setting_speaker(cJSON_IsTrue(j_spk));
            if (cJSON_IsNumber(j_mg)) botbod_app_apply_setting_mic_gain((int)j_mg->valuedouble);
            if (cJSON_IsBool(j_mm)) botbod_app_apply_setting_mic_muted(cJSON_IsTrue(j_mm));
            if (cJSON_IsBool(j_dnd)) botbod_app_apply_setting_dnd(cJSON_IsTrue(j_dnd));
            bool settings_ok = true;
            bool dev_is_en = (botbod_i18n_get_lang() == BOTBOD_LANG_EN);
            if (cJSON_IsString(j_av) && j_av->valuestring) {
                if (!botbod_app_apply_setting_avatar(j_av->valuestring)) {
                    settings_ok = false;
                    err_code = "AVATAR_PACK_UNAVAILABLE";
                    err_msg = dev_is_en ? "Target avatar pack is unavailable or not ready"
                                        : "目标形象外观包不可用或未就绪";
                }
            }
            if (cJSON_IsString(j_lang) && j_lang->valuestring) {
                if (!botbod_app_apply_setting_lang(j_lang->valuestring)) {
                    settings_ok = false;
                    err_code = "INVALID_LANGUAGE";
                    err_msg = dev_is_en ? "Unsupported UI language code"
                                        : "不支持的界面语言参数";
                }
            }
            snprintf(res_json, sizeof(res_json),
                     "{\"brightness\":%d,\"sleep\":%d,\"volume\":%d,\"speaker\":%s,"
                     "\"mic_gain\":%d,\"mic_muted\":%s,\"avatar_pack\":\"%s\",\"dnd\":%s,\"lang\":\"%s\"}",
                     botbod_board_get_brightness(), botbod_app_get_sleep_sec(),
                     botbod_board_get_volume(),
                     botbod_board_get_speaker_enabled() ? "true" : "false",
                     botbod_board_get_mic_gain(),
                     botbod_app_get_mic_muted() ? "true" : "false",
                     botbod_avatar_get_pack(),
                     botbod_app_get_dnd() ? "true" : "false",
                     botbod_app_get_lang());
            ok = settings_ok;
        }
    } else if (strcmp(inv->command, "sensors.read") == 0 ||
               strcmp(inv->command, "botbod_read_sensors") == 0 ||
               strcmp(inv->command, "device.read_sensors") == 0 ||
               strcmp(inv->command, "read_sensors") == 0) {
        /* 严格区分真实传感器采样（带单位、状态与时间戳）和本机配置项 */
        botbod_imu_state_t imu;
        memset(&imu, 0, sizeof(imu));
        bool imu_ok = botbod_imu_get_state(&imu) && imu.ready;
        uint64_t ts = now_ms();
        if (imu_ok) {
            snprintf(res_json, sizeof(res_json),
                     "{\"captured_at_ms\":%llu,\"sensors\":{"
                     "\"imu_accel_z\":{\"value\":%.3f,\"unit\":\"g\",\"status\":\"ok\"},"
                     "\"imu_flip_count\":{\"value\":%lu,\"unit\":\"count\",\"status\":\"ok\"}"
                     "},\"settings\":{\"wifi\":%s,\"mic_muted\":%s,\"dnd\":%s}}",
                     (unsigned long long)ts, (double)imu.az_g,
                     (unsigned long)imu.flip_count,
                     atomic_load(&s_wifi_connected) ? "true" : "false",
                     botbod_app_get_mic_muted() ? "true" : "false",
                     botbod_app_get_dnd() ? "true" : "false");
        } else {
            snprintf(res_json, sizeof(res_json),
                     "{\"captured_at_ms\":%llu,\"sensors\":{"
                     "\"imu\":{\"value\":false,\"unit\":\"\",\"status\":\"unavailable\"}"
                     "},\"settings\":{\"wifi\":%s,\"mic_muted\":%s,\"dnd\":%s}}",
                     (unsigned long long)ts,
                     atomic_load(&s_wifi_connected) ? "true" : "false",
                     botbod_app_get_mic_muted() ? "true" : "false",
                     botbod_app_get_dnd() ? "true" : "false");
        }
        ok = true;
    } else if (strcmp(inv->command, "device.speak") == 0 ||
               strcmp(inv->command, "display.subtitle") == 0) {
        const cJSON *j_txt = args ? cJSON_GetObjectItemCaseSensitive(args, "text") : NULL;
        const cJSON *j_mid = args ? cJSON_GetObjectItemCaseSensitive(args, "message_id") : NULL;
        if (cJSON_IsString(j_txt) && j_txt->valuestring) {
            const char *bind_mid = (cJSON_IsString(j_mid) && j_mid->valuestring && j_mid->valuestring[0])
                                       ? j_mid->valuestring
                                       : inv->invoke_id;
            if (strcmp(inv->command, "device.speak") == 0 && bind_mid && bind_mid[0] != '\0' &&
                s_arx_mutex && xSemaphoreTake(s_arx_mutex, pdMS_TO_TICKS(10)) == pdTRUE) {
                if (botbod_audio_rx_gate_on_new_stream_id(&s_arx_gate, 0u, bind_mid)) {
                    net_copy_cstr(s_arx_expected_msg_id, sizeof(s_arx_expected_msg_id), bind_mid);
                    net_copy_cstr(s_arx_msg_id, sizeof(s_arx_msg_id), bind_mid);
                }
                xSemaphoreGive(s_arx_mutex);
            }
            botbod_app_poke_activity();
            botbod_app_show_subtitle(j_txt->valuestring);
            botbod_ui_menu_record_chat(false, j_txt->valuestring);
            snprintf(res_json, sizeof(res_json),
                     "{\"subtitle_shown\":true,\"audio_played\":false,\"message_id\":\"%s\"}",
                     (bind_mid && bind_mid[0]) ? bind_mid : "");
            ok = true;
        } else {
            err_code = "INVALID_ARGS";
            err_msg = "缺少 text 参数";
        }
    } else if (strcmp(inv->command, "wardrobe.install_outfit") == 0) {
        if (!args || !cJSON_IsObject(args)) {
            err_code = "INVALID_ARGS";
            err_msg = "wardrobe.install_outfit 缺少有效 JSON 对象参数";
        } else {
            const cJSON *j_oid = cJSON_GetObjectItemCaseSensitive(args, "outfit_id");
            const cJSON *j_name = cJSON_GetObjectItemCaseSensitive(args, "name");
            const cJSON *j_url = cJSON_GetObjectItemCaseSensitive(args, "url");
            const cJSON *j_size = cJSON_GetObjectItemCaseSensitive(args, "size_bytes");
            const cJSON *j_sha = cJSON_GetObjectItemCaseSensitive(args, "sha256");
            const cJSON *j_fx = cJSON_GetObjectItemCaseSensitive(args, "effect");
            if (!cJSON_IsString(j_oid) || !j_oid->valuestring ||
                !cJSON_IsString(j_url) || !j_url->valuestring ||
                !cJSON_IsNumber(j_size) || j_size->valuedouble <= 0 ||
                !cJSON_IsString(j_sha) || !j_sha->valuestring) {
                err_code = "INVALID_ARGS";
                err_msg = "wardrobe.install_outfit 缺少必要字段 (outfit_id/url/size_bytes/sha256)";
            } else {
                botbod_outfit_install_req_t req;
                memset(&req, 0, sizeof(req));
                net_copy_cstr(req.outfit_id, sizeof(req.outfit_id), j_oid->valuestring);
                net_copy_cstr(req.outfit_name, sizeof(req.outfit_name),
                              (cJSON_IsString(j_name) && j_name->valuestring && j_name->valuestring[0])
                                  ? j_name->valuestring
                                  : j_oid->valuestring);
                net_copy_cstr(req.url, sizeof(req.url), j_url->valuestring);
                net_copy_cstr(req.sha256_hex, sizeof(req.sha256_hex), j_sha->valuestring);
                req.size_bytes = (uint32_t)j_size->valuedouble;
                req.effect_override = -1;
                if (cJSON_IsString(j_fx) && j_fx->valuestring) {
                    uint8_t fx_id = 0u;
                    if (botbod_wardrobe_parse_effect(j_fx->valuestring, &fx_id)) {
                        req.effect_override = (int8_t)fx_id;
                    }
                }
                static char s_inst_err[96];
                s_inst_err[0] = '\0';
                if (botbod_wardrobe_start_install(&req, s_inst_err, sizeof(s_inst_err))) {
                    snprintf(res_json, sizeof(res_json),
                             "{\"ok\":true,\"status\":\"installing\",\"outfit_id\":\"%s\"}",
                             req.outfit_id);
                    ok = true;
                } else {
                    err_code = "WARDROBE_INSTALL_REJECTED";
                    err_msg = s_inst_err[0] ? s_inst_err : "无法启动无线换装任务";
                }
            }
        }
    } else if (strcmp(inv->command, "wardrobe.sync_catalog") == 0) {
        if (!args || !cJSON_IsObject(args)) {
            err_code = "INVALID_ARGS";
            err_msg = "wardrobe.sync_catalog 缺少有效参数";
        } else {
            const cJSON *j_list = cJSON_GetObjectItemCaseSensitive(args, "outfits");
            const cJSON *j_czh = cJSON_GetObjectItemCaseSensitive(args, "custom_status_zh");
            const cJSON *j_cen = cJSON_GetObjectItemCaseSensitive(args, "custom_status_en");
            const cJSON *j_auto = cJSON_GetObjectItemCaseSensitive(args, "auto_enabled");
            botbod_wardrobe_outfit_entry_t *entries = NULL;
            size_t cnt = 0u;
            if (cJSON_IsArray(j_list)) {
                entries = heap_caps_calloc(BOTBOD_WARDROBE_CATALOG_MAX,
                                           sizeof(botbod_wardrobe_outfit_entry_t),
                                           MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
                if (entries) {
                    const cJSON *it = NULL;
                    cJSON_ArrayForEach(it, j_list) {
                        if (cnt >= BOTBOD_WARDROBE_CATALOG_MAX || !cJSON_IsObject(it)) continue;
                        const cJSON *ji = cJSON_GetObjectItemCaseSensitive(it, "id");
                        const cJSON *jzh = cJSON_GetObjectItemCaseSensitive(it, "name_zh");
                        const cJSON *jen = cJSON_GetObjectItemCaseSensitive(it, "name_en");
                        const cJSON *jacc = cJSON_GetObjectItemCaseSensitive(it, "accent_hex");
                        const cJSON *jrdy = cJSON_GetObjectItemCaseSensitive(it, "ready");
                        const cJSON *jcst = cJSON_GetObjectItemCaseSensitive(it, "is_custom");
                        if (!cJSON_IsString(ji) || !ji->valuestring || !ji->valuestring[0]) continue;
                        net_copy_cstr(entries[cnt].id, sizeof(entries[cnt].id), ji->valuestring);
                        net_copy_cstr(entries[cnt].name_zh, sizeof(entries[cnt].name_zh),
                                      (cJSON_IsString(jzh) && jzh->valuestring) ? jzh->valuestring : ji->valuestring);
                        net_copy_cstr(entries[cnt].name_en, sizeof(entries[cnt].name_en),
                                      (cJSON_IsString(jen) && jen->valuestring) ? jen->valuestring : ji->valuestring);
                        entries[cnt].accent_hex = cJSON_IsNumber(jacc) ? (uint32_t)jacc->valuedouble : 0xF59E0Bu;
                        entries[cnt].ready = !cJSON_IsBool(jrdy) || cJSON_IsTrue(jrdy);
                        entries[cnt].is_custom = cJSON_IsBool(jcst) && cJSON_IsTrue(jcst);
                        cnt++;
                    }
                }
            }
            bool auto_on = cJSON_IsBool(j_auto) ? cJSON_IsTrue(j_auto) : botbod_wardrobe_get_auto_enabled();
            botbod_wardrobe_sync_catalog(
                entries, cnt,
                (cJSON_IsString(j_czh) && j_czh->valuestring) ? j_czh->valuestring : "",
                (cJSON_IsString(j_cen) && j_cen->valuestring) ? j_cen->valuestring : "",
                auto_on);
            if (entries) {
                heap_caps_free(entries);
            }
            botbod_ui_menu_sync_settings();
            snprintf(res_json, sizeof(res_json), "{\"ok\":true,\"synced\":%u}", (unsigned)cnt);
            ok = true;
        }
    } else if (strcmp(inv->command, "wardrobe.set") == 0 ||
               strcmp(inv->command, "botbod_set_wardrobe") == 0) {
        if (!args || !cJSON_IsObject(args)) {
            err_code = "INVALID_ARGS";
            err_msg = "wardrobe.set 缺少有效 JSON 对象参数";
        } else {
            const cJSON *j_fx = cJSON_GetObjectItemCaseSensitive(args, "effect");
            const cJSON *j_clear = cJSON_GetObjectItemCaseSensitive(args, "clear_all");
            const cJSON *j_auto = cJSON_GetObjectItemCaseSensitive(args, "auto_enabled");
            bool type_ok =
                (!j_fx || cJSON_IsNull(j_fx) || cJSON_IsString(j_fx)) &&
                (!j_clear || cJSON_IsNull(j_clear) || cJSON_IsBool(j_clear)) &&
                (!j_auto || cJSON_IsNull(j_auto) || cJSON_IsBool(j_auto));
            if (!type_ok) {
                err_code = "INVALID_ARGS";
                err_msg = "wardrobe.set 字段类型无效";
            } else {
                const char *s_fx = (cJSON_IsString(j_fx) && j_fx->valuestring) ? j_fx->valuestring : NULL;
                bool clear_all = cJSON_IsBool(j_clear) && cJSON_IsTrue(j_clear);
                if (cJSON_IsBool(j_auto)) {
                    botbod_wardrobe_set_auto_enabled(cJSON_IsTrue(j_auto), true);
                }
                if (botbod_wardrobe_apply_effect_str(s_fx, clear_all, true, true)) {
                    botbod_app_poke_activity();
                    botbod_ui_menu_sync_settings();
                    char wd_json[256];
                    botbod_wardrobe_format_json(wd_json, sizeof(wd_json));
                    snprintf(res_json, sizeof(res_json), "{\"ok\":true,\"wardrobe\":%s}", wd_json);
                    ok = true;
                } else {
                    err_code = "INVALID_WARDROBE_ITEM";
                    err_msg = "氛围特效参数无效";
                }
            }
        }
    } else if (strcmp(inv->command, "wardrobe.get") == 0) {
        char wd_json[256];
        botbod_wardrobe_format_json(wd_json, sizeof(wd_json));
        snprintf(res_json, sizeof(res_json), "{\"ok\":true,\"wardrobe\":%s}", wd_json);
        ok = true;
    }

    if (args) {
        cJSON_Delete(args);
    }
    send_device_result(inv->invoke_id, ok, res_json, err_code, err_msg);
}

/* 解析中枢下发的扩展原语 bot.list 结果并动态刷新本地智能体清单 */
static bool try_handle_bot_list_frame(const char *data, int len) {
    cJSON *root = cJSON_ParseWithLength(data, (size_t)len);
    if (!root) {
        return false;
    }
    const cJSON *j_type = cJSON_GetObjectItemCaseSensitive(root, "type");
    const cJSON *j_payload = cJSON_GetObjectItemCaseSensitive(root, "payload");
    if (!cJSON_IsString(j_type) || !j_type->valuestring ||
        strcmp(j_type->valuestring, "bot.list") != 0 ||
        !cJSON_IsObject(j_payload)) {
        cJSON_Delete(root);
        return false;
    }
    const cJSON *j_dir = cJSON_GetObjectItemCaseSensitive(j_payload, "direction");
    const cJSON *j_bots = cJSON_GetObjectItemCaseSensitive(j_payload, "bots");
    const cJSON *j_active = cJSON_GetObjectItemCaseSensitive(j_payload, "active_bot_id");
    if (cJSON_IsString(j_dir) && j_dir->valuestring &&
        strcmp(j_dir->valuestring, "result") == 0 && cJSON_IsArray(j_bots) && s_ws_bots_tmp) {
        memset(s_ws_bots_tmp, 0, BOTBOD_MAX_BOTS * sizeof(botbod_ui_bot_entry_t));
        size_t cnt = 0;
        const cJSON *item = NULL;
        cJSON_ArrayForEach(item, j_bots) {
            if (cnt >= BOTBOD_MAX_BOTS || !cJSON_IsObject(item)) {
                continue;
            }
            const cJSON *j_enabled = cJSON_GetObjectItemCaseSensitive(item, "enabled");
            if (cJSON_IsBool(j_enabled) && cJSON_IsFalse(j_enabled)) {
                continue;
            }
            const cJSON *j_id = cJSON_GetObjectItemCaseSensitive(item, "id");
            const cJSON *j_name = cJSON_GetObjectItemCaseSensitive(item, "display_name");
            const cJSON *j_rt = cJSON_GetObjectItemCaseSensitive(item, "realtime_voice");
            if (!cJSON_IsString(j_id) || !j_id->valuestring || !j_id->valuestring[0]) {
                continue;
            }
            net_copy_cstr(s_ws_bots_tmp[cnt].id, sizeof(s_ws_bots_tmp[cnt].id), j_id->valuestring);
            const char *dn = (cJSON_IsString(j_name) && j_name->valuestring && j_name->valuestring[0])
                                 ? j_name->valuestring
                                 : j_id->valuestring;
            net_copy_cstr(s_ws_bots_tmp[cnt].display_name,
                          sizeof(s_ws_bots_tmp[cnt].display_name), dn);
            s_ws_bots_tmp[cnt].realtime_voice = (cJSON_IsBool(j_rt) && cJSON_IsTrue(j_rt));
            cnt++;
        }
        const char *active_id = (cJSON_IsString(j_active) && j_active->valuestring)
                                    ? j_active->valuestring
                                    : NULL;
        if (cnt > 0) {
            size_t rt_cnt = 0u;
            for (size_t i = 0u; i < cnt; ++i) {
                if (s_ws_bots_tmp[i].realtime_voice) {
                    rt_cnt++;
                }
            }
            botbod_ui_update_bots(s_ws_bots_tmp, cnt, active_id);
            if (active_id && active_id[0] != '\0') {
                char saved_bot[BOTBOD_BOT_ID_MAX + 1] = "";
                if (!botbod_net_nvs_get_str("bb_active_bot", saved_bot, sizeof(saved_bot)) ||
                    strcmp(saved_bot, active_id) != 0) {
                    botbod_net_nvs_set_str("bb_active_bot", active_id);
                }
            }
            ESP_LOGI(TAG, "已同步中枢真实智能体清单 (%u 个, realtime_voice=%u, active=%s)",
                     (unsigned)cnt, (unsigned)rt_cnt, active_id ? active_id : "-");
        }
    }
    cJSON_Delete(root);
    return true;
}

/* 将中枢下发的错误原因友好呈现在圆屏上，并退出思考态，杜绝静默无响应 */
static void show_hub_error_to_user(const char *code, const char *msg) {
    const char *safe_code = (code && code[0]) ? code : "HUB_ERROR";
    const char *safe_msg = (msg && msg[0]) ? msg : NULL;
    ESP_LOGW(TAG, "收到中枢异常通知 (code=%s): %s", safe_code, safe_msg ? safe_msg : "-");

    /* 仅退出非审批的思考/回复态，避免卡在戴耳机死等 */
    if (!botbod_ui_has_approval() && botbod_app_get_mood() != 4u) {
        botbod_app_set_mood(0u);
    }
    botbod_app_poke_activity();

    const char *display = safe_msg;
    if (!display) {
        if (strcmp(safe_code, "BOT_NOT_FOUND") == 0) {
            display = bb_tr(BB_STR_ERR_BOT_UNAVAILABLE);
        } else if (strcmp(safe_code, "MEDIA_PIPELINE_ERROR") == 0) {
            display = bb_tr(BB_STR_ERR_VOICE_STT);
        } else {
            display = bb_tr(BB_STR_ERR_HUB_GENERIC);
        }
    }
    char short_buf[160];
    net_copy_cstr(short_buf, sizeof(short_buf), display);
    botbod_ui_show_toast(short_buf);
    botbod_app_show_subtitle(short_buf);
}

/* 解析中枢下发的顶层 error 控制帧，在圆屏显式告知用户失败原因 */
static bool try_handle_error_frame(const char *data, int len) {
    cJSON *root = cJSON_ParseWithLength(data, (size_t)len);
    if (!root) {
        return false;
    }
    const cJSON *j_type = cJSON_GetObjectItemCaseSensitive(root, "type");
    const cJSON *j_payload = cJSON_GetObjectItemCaseSensitive(root, "payload");
    if (!cJSON_IsString(j_type) || !j_type->valuestring ||
        strcmp(j_type->valuestring, "error") != 0 ||
        !cJSON_IsObject(j_payload)) {
        cJSON_Delete(root);
        return false;
    }
    const cJSON *j_code = cJSON_GetObjectItemCaseSensitive(j_payload, "code");
    const cJSON *j_msg = cJSON_GetObjectItemCaseSensitive(j_payload, "message");
    const cJSON *j_ref = cJSON_GetObjectItemCaseSensitive(j_payload, "ref_id");
    if (!cJSON_IsString(j_ref)) {
        j_ref = cJSON_GetObjectItemCaseSensitive(root, "ref_id");
    }
    const char *code = (cJSON_IsString(j_code) && j_code->valuestring) ? j_code->valuestring : "";
    const char *msg = (cJSON_IsString(j_msg) && j_msg->valuestring) ? j_msg->valuestring : "";
    const char *ref_id = (cJSON_IsString(j_ref) && j_ref->valuestring) ? j_ref->valuestring : "";
    /* 兼容旧版云端兜底：若对端拒收 audio.progress / audio.played 扩展帧，静默关闭遥测且绝不打断播报与字幕 */
    bool is_audio_telem_err =
        (strncmp(ref_id, "aprg-", 5) == 0 || strncmp(ref_id, "aply-", 5) == 0 ||
         strstr(msg, "audio.progress") != NULL || strstr(msg, "audio.played") != NULL);
    if (is_audio_telem_err) {
        atomic_store_explicit(&s_hub_supports_audio_telemetry, false, memory_order_release);
        audio_telem_reset();
        ESP_LOGW(TAG, "对端中枢不支持音频进度遥测 (code=%s, ref=%s)，已静默降级关闭",
                 code[0] ? code : "-", ref_id[0] ? ref_id : "-");
        cJSON_Delete(root);
        return true;
    }
    /* 兼容旧版云端兜底：若对端拒收 voice.session 扩展帧（含握手期间无 ref_id 的协议拒收与
     * UNSUPPORTED_PRIMITIVE），立即标记本次连接静默降级并安全退出通话态，下一次短按自动回退单回合 */
    bool proto_unsup =
        (strcmp(code, "UNKNOWN_MESSAGE_TYPE") == 0 ||
         strcmp(code, "UNSUPPORTED_MESSAGE_TYPE") == 0 ||
         strcmp(code, "UNSUPPORTED_PRIMITIVE") == 0 ||
         strcmp(code, "INVALID_ENVELOPE") == 0 ||
         strcmp(code, "UNSUPPORTED_VOICE_ACTION") == 0);
    bool vs_opening_now = false;
    if (proto_unsup && atomic_load_explicit(&s_vs_active, memory_order_acquire) &&
        !atomic_load_explicit(&s_vs_open, memory_order_acquire)) {
        vs_opening_now = true;
    }
    bool is_vs_err =
        (strncmp(ref_id, "vso-", 4) == 0 || strncmp(ref_id, "vsb-", 4) == 0 ||
         strncmp(ref_id, "vsc-", 4) == 0 || strstr(msg, "voice.session") != NULL ||
         vs_opening_now);
    if (is_vs_err) {
        vs_lock();
        (void)apply_pending_vs_reset_locked();
        (void)botbod_vs_on_remote_closed_or_error(&s_vs_sm, NULL, true, proto_unsup);
        vs_restore_default_prebuf_locked();
        vs_sync_atomics_locked();
        vs_unlock();
        voice_tx_purge_pending_pcm();
        ESP_LOGW(TAG, "中枢拒收 voice.session (code=%s, ref=%s, proto_unsup=%d)，已安全回退",
                 code[0] ? code : "-", ref_id[0] ? ref_id : "-", proto_unsup ? 1 : 0);
        if (proto_unsup) {
            if (!botbod_ui_has_approval() && botbod_app_get_mood() != 4u) {
                botbod_app_set_mood(0u);
            }
            cJSON_Delete(root);
            return true;
        }
    }
    /* 审批提交被中枢拒收或已过期时，立即无栈开销解除当前提交中卡片，不污染界面视图呈现态 */
    if (strcmp(code, "APPROVAL_TIMEOUT") == 0 ||
        strcmp(code, "APPROVAL_ALREADY_RESOLVED") == 0 ||
        strcmp(code, "APPROVAL_NOT_FOUND") == 0 ||
        strcmp(code, "APPROVAL_NODE_MISMATCH") == 0 ||
        strcmp(code, "REPLAY_DETECTED") == 0) {
        (void)botbod_ui_revoke_submitting_approval();
    }
    show_hub_error_to_user(code, msg);
    cJSON_Delete(root);
    return true;
}

/* 解析中枢下发的 avatar.cue 语境情绪与起手动作控制帧，驱动活体导演三拍反应 */
static bool try_handle_avatar_cue_frame(const char *data, int len) {
    cJSON *root = cJSON_ParseWithLength(data, (size_t)len);
    if (!root) {
        return false;
    }
    const cJSON *j_type = cJSON_GetObjectItemCaseSensitive(root, "type");
    const cJSON *j_payload = cJSON_GetObjectItemCaseSensitive(root, "payload");
    if (!cJSON_IsString(j_type) || !j_type->valuestring ||
        strcmp(j_type->valuestring, "avatar.cue") != 0 ||
        !cJSON_IsObject(j_payload)) {
        cJSON_Delete(root);
        return false;
    }
    const cJSON *j_emo = cJSON_GetObjectItemCaseSensitive(j_payload, "emotion");
    const cJSON *j_gest = cJSON_GetObjectItemCaseSensitive(j_payload, "gesture");
    const cJSON *j_pace = cJSON_GetObjectItemCaseSensitive(j_payload, "pace");
    const char *emo = (cJSON_IsString(j_emo) && j_emo->valuestring) ? j_emo->valuestring : "neutral";
    const char *gest = (cJSON_IsString(j_gest) && j_gest->valuestring) ? j_gest->valuestring : "none";
    const char *pace = (cJSON_IsString(j_pace) && j_pace->valuestring) ? j_pace->valuestring : "calm";
    botbod_app_poke_activity();
    botbod_avatar_on_speech_cue(emo, gest, pace);
    ESP_LOGI(TAG, "收到语境反应指令 avatar.cue (emotion=%s, gesture=%s, pace=%s)", emo, gest, pace);
    cJSON_Delete(root);
    return true;
}

/* 解析中枢下发的 approval.revoke / approval.result 确认与撤回帧 */
static bool try_handle_approval_ack_or_revoke_frame(const char *data, int len) {
    cJSON *root = cJSON_ParseWithLength(data, (size_t)len);
    if (!root) {
        return false;
    }
    const cJSON *j_type = cJSON_GetObjectItemCaseSensitive(root, "type");
    const cJSON *j_payload = cJSON_GetObjectItemCaseSensitive(root, "payload");
    if (!cJSON_IsString(j_type) || !j_type->valuestring || !cJSON_IsObject(j_payload)) {
        cJSON_Delete(root);
        return false;
    }
    bool is_revoke = (strcmp(j_type->valuestring, "approval.revoke") == 0 ||
                      strcmp(j_type->valuestring, "approval.cancel") == 0);
    bool is_result = (strcmp(j_type->valuestring, "approval.result") == 0 ||
                      strcmp(j_type->valuestring, "approval.ack") == 0);
    if (!is_revoke && !is_result) {
        cJSON_Delete(root);
        return false;
    }
    const cJSON *j_aid = cJSON_GetObjectItemCaseSensitive(j_payload, "approval_id");
    if (cJSON_IsString(j_aid) && j_aid->valuestring && j_aid->valuestring[0]) {
        bool removed = botbod_ui_revoke_approval_by_id(j_aid->valuestring);
        if (removed) {
            const cJSON *j_dec = cJSON_GetObjectItemCaseSensitive(j_payload, "decision");
            const char *dec = (cJSON_IsString(j_dec) && j_dec->valuestring) ? j_dec->valuestring : "";
            if (is_result && strcmp(dec, "approve") == 0) {
                botbod_app_set_mood(5u);
                botbod_ui_show_toast(bb_tr(BB_STR_TOAST_APPROVAL_APPROVED));
            } else if (is_result && strcmp(dec, "cancelled") == 0) {
                botbod_app_set_mood(0u);
                botbod_ui_show_toast(bb_tr(BB_STR_TOAST_APPROVAL_DEFERRED));
            } else {
                botbod_app_set_mood(0u);
                botbod_ui_show_toast(bb_tr(BB_STR_TOAST_APPROVAL_DENIED));
            }
        }
    }
    cJSON_Delete(root);
    return true;
}

/* 解析中枢下发的 audio.config 自适应下行音频预缓冲水线配置帧 */
static bool try_handle_audio_config_frame(const char *data, int len) {
    cJSON *root = cJSON_ParseWithLength(data, (size_t)len);
    if (!root) {
        return false;
    }
    const cJSON *j_type = cJSON_GetObjectItemCaseSensitive(root, "type");
    const cJSON *j_payload = cJSON_GetObjectItemCaseSensitive(root, "payload");
    if (!cJSON_IsString(j_type) || !j_type->valuestring ||
        strcmp(j_type->valuestring, "audio.config") != 0 ||
        !cJSON_IsObject(j_payload)) {
        cJSON_Delete(root);
        return false;
    }
    const cJSON *j_pre = cJSON_GetObjectItemCaseSensitive(j_payload, "prebuf_ms");
    const cJSON *j_re = cJSON_GetObjectItemCaseSensitive(j_payload, "rebuf_ms");
    const cJSON *j_eos = cJSON_GetObjectItemCaseSensitive(j_payload, "short_eos_immediate");
    const cJSON *j_gen = cJSON_GetObjectItemCaseSensitive(j_payload, "generation");
    const cJSON *j_mid = cJSON_GetObjectItemCaseSensitive(j_payload, "message_id");
    const cJSON *j_rsn = cJSON_GetObjectItemCaseSensitive(j_payload, "reason");

    botbod_audio_prebuf_cfg_t cfg = {
        .prebuf_ms = (uint32_t)atomic_load_explicit(&s_arx_prebuf_ms, memory_order_acquire),
        .rebuf_ms = (uint32_t)atomic_load_explicit(&s_arx_rebuf_ms, memory_order_acquire),
        .short_eos_immediate = atomic_load_explicit(&s_arx_short_eos_immediate, memory_order_acquire),
        .generation = (uint32_t)atomic_load_explicit(&s_arx_gen, memory_order_acquire),
    };
    uint32_t raw_pre = (cJSON_IsNumber(j_pre) && j_pre->valuedouble > 0) ? (uint32_t)j_pre->valuedouble : 0u;
    bool has_re = (cJSON_IsNumber(j_re) && j_re->valuedouble >= 0);
    uint32_t raw_re = has_re ? (uint32_t)j_re->valuedouble : 0u;
    bool has_eos = cJSON_IsBool(j_eos);
    bool eos_imm = has_eos ? cJSON_IsTrue(j_eos) : cfg.short_eos_immediate;
    bool has_gen = (cJSON_IsNumber(j_gen) && j_gen->valuedouble >= 0);
    uint32_t raw_gen = has_gen ? (uint32_t)j_gen->valuedouble : cfg.generation;
    const char *reason = (cJSON_IsString(j_rsn) && j_rsn->valuestring) ? j_rsn->valuestring : "-";

    botbod_audio_normalize_config(raw_pre, has_re, raw_re, has_eos, eos_imm, has_gen, raw_gen, &cfg);
    atomic_store_explicit(&s_hub_supports_audio_telemetry, true, memory_order_release);
    bool vs_active_now = atomic_load_explicit(&s_vs_active, memory_order_acquire);
    if (vs_active_now) {
        /* 实时语音通话活跃期间保留低延迟缓冲水线，仅将中枢新下发的常规水线暂存供挂断后恢复 */
        vs_lock();
        (void)apply_pending_vs_reset_locked();
        if (s_vs_sm.state != BOTBOD_VS_IDLE) {
            s_vs_saved_prebuf_ms = cfg.prebuf_ms;
            s_vs_saved_rebuf_ms = cfg.rebuf_ms;
            s_vs_prebuf_overridden = true;
        } else {
            atomic_store_explicit(&s_arx_prebuf_ms, cfg.prebuf_ms, memory_order_release);
            atomic_store_explicit(&s_arx_rebuf_ms, cfg.rebuf_ms, memory_order_release);
        }
        vs_unlock();
    } else {
        atomic_store_explicit(&s_arx_prebuf_ms, cfg.prebuf_ms, memory_order_release);
        atomic_store_explicit(&s_arx_rebuf_ms, cfg.rebuf_ms, memory_order_release);
    }
    atomic_store_explicit(&s_arx_short_eos_immediate, cfg.short_eos_immediate, memory_order_release);
    if (has_gen) {
        atomic_store_explicit(&s_arx_gen, cfg.generation, memory_order_release);
    }
    if (strcmp(reason, "handoff_stop_origin") == 0 ||
        strcmp(reason, "voice_stop_playout") == 0) {
        /* 跨端交接停原端或语音指令停声：立刻清空本机残留播报并开启防复播门控，拦截在途旧音频帧 */
        stop_audio_playback_internal(false, !vs_active_now, cfg.generation);
        if (!botbod_ui_has_approval() && botbod_app_get_mood() == 3u) {
            botbod_app_set_mood(vs_active_now ? 1u : 0u);
        }
    } else if (s_arx_mutex && xSemaphoreTake(s_arx_mutex, pdMS_TO_TICKS(10)) == pdTRUE) {
        const char *cfg_mid =
            (cJSON_IsString(j_mid) && j_mid->valuestring && j_mid->valuestring[0] != '\0')
                ? j_mid->valuestring
                : NULL;
        bool allowed_new = botbod_audio_rx_gate_on_new_stream_id(
            &s_arx_gate, has_gen ? cfg.generation : 0u, cfg_mid);
        if (allowed_new && cfg_mid) {
            net_copy_cstr(s_arx_expected_msg_id, sizeof(s_arx_expected_msg_id), cfg_mid);
            net_copy_cstr(s_arx_msg_id, sizeof(s_arx_msg_id), cfg_mid);
        }
        xSemaphoreGive(s_arx_mutex);
    }
    if (s_arx_sem) {
        xSemaphoreGive(s_arx_sem);
    }
    ESP_LOGI(TAG, "收到自适应缓冲配置 audio.config (prebuf=%lums, rebuf=%lums, short_eos=%d, gen=%lu, reason=%s)",
             (unsigned long)cfg.prebuf_ms, (unsigned long)cfg.rebuf_ms,
             cfg.short_eos_immediate ? 1 : 0, (unsigned long)cfg.generation, reason);
    cJSON_Delete(root);
    return true;
}

/* 解析中枢下发的 voice.session 实时语音通话控制帧（opened / barge_in / closed / error） */
static bool try_handle_voice_session_frame(const char *data, int len) {
    cJSON *root = cJSON_ParseWithLength(data, (size_t)len);
    if (!root) {
        return false;
    }
    const cJSON *j_type = cJSON_GetObjectItemCaseSensitive(root, "type");
    const cJSON *j_payload = cJSON_GetObjectItemCaseSensitive(root, "payload");
    if (!cJSON_IsString(j_type) || !j_type->valuestring ||
        strcmp(j_type->valuestring, "voice.session") != 0 ||
        !cJSON_IsObject(j_payload)) {
        cJSON_Delete(root);
        return false;
    }
    const cJSON *j_sid = cJSON_GetObjectItemCaseSensitive(j_payload, "session_id");
    const cJSON *j_act = cJSON_GetObjectItemCaseSensitive(j_payload, "action");
    const cJSON *j_rsn = cJSON_GetObjectItemCaseSensitive(j_payload, "reason");
    const cJSON *j_sr = cJSON_GetObjectItemCaseSensitive(j_payload, "sample_rate");
    const cJSON *j_fms = cJSON_GetObjectItemCaseSensitive(j_payload, "frame_ms");
    const cJSON *j_gen = cJSON_GetObjectItemCaseSensitive(j_payload, "generation_id");

    const char *sid = (cJSON_IsString(j_sid) && j_sid->valuestring) ? j_sid->valuestring : "";
    const char *act = (cJSON_IsString(j_act) && j_act->valuestring) ? j_act->valuestring : "";
    const char *rsn = (cJSON_IsString(j_rsn) && j_rsn->valuestring) ? j_rsn->valuestring : "";
    uint32_t sr = (cJSON_IsNumber(j_sr) && j_sr->valuedouble > 0) ? (uint32_t)j_sr->valuedouble : 0u;
    uint8_t fms = (cJSON_IsNumber(j_fms) && j_fms->valuedouble > 0) ? (uint8_t)j_fms->valuedouble : 0u;
    uint32_t gen_id = (cJSON_IsNumber(j_gen) && j_gen->valuedouble >= 0) ? (uint32_t)j_gen->valuedouble : 0u;

    if (strcmp(act, "opened") == 0) {
        bool was_barge_ack = false;
        bool was_opening = false;
        vs_lock();
        apply_pending_vs_reset_locked();
        was_opening = (s_vs_sm.state == BOTBOD_VS_OPENING);
        bool accepted = botbod_vs_on_opened(&s_vs_sm, sid, rsn, sr, fms, now_ms(), &was_barge_ack);
        if (accepted && was_opening) {
            vs_apply_low_latency_prebuf_locked();
        }
        vs_sync_atomics_locked();
        vs_unlock();
        if (accepted) {
            botbod_app_poke_activity();
            if (was_barge_ack) {
                ESP_LOGI(TAG, "收到实时语音打断确认 voice.session(opened/barge_in_acknowledged, sid=%s)", sid);
            } else {
                if (was_opening) {
                    /* 建连完成复位旧单回合下行屏蔽门控，确保实时回复首帧绝不被遗留门控误杀 */
                    if (s_arx_mutex && xSemaphoreTake(s_arx_mutex, pdMS_TO_TICKS(10)) == pdTRUE) {
                        botbod_audio_rx_gate_reset(&s_arx_gate);
                        s_arx_msg_id[0] = '\0';
                        s_arx_expected_msg_id[0] = '\0';
                        xSemaphoreGive(s_arx_mutex);
                    }
                    botbod_ui_show_toast(bb_tr(BB_STR_TOAST_LIVE_VOICE_ON));
                }
                if (!botbod_ui_has_approval() && botbod_app_get_mood() != 4u) {
                    botbod_app_set_mood(1u);
                }
                ESP_LOGI(TAG, "实时语音通话已建连 voice.session(opened, sid=%s, sr=%lu, fms=%u)",
                         sid, (unsigned long)(sr ? sr : 16000u), (unsigned)(fms ? fms : 20u));
            }
        }
    } else if (strcmp(act, "barge_in") == 0) {
        vs_lock();
        apply_pending_vs_reset_locked();
        bool accepted = botbod_vs_on_upstream_barge_in(&s_vs_sm, sid, gen_id, now_ms());
        vs_sync_atomics_locked();
        vs_unlock();
        if (accepted) {
            stop_audio_playback_for_voice_session(false);
            if (!botbod_ui_has_approval() && botbod_app_get_mood() != 4u) {
                botbod_app_set_mood(1u);
            }
            ESP_LOGI(TAG, "收到云端 VAD 打断 voice.session(barge_in, sid=%s, gen=%lu, reason=%s)",
                     sid, (unsigned long)gen_id, rsn[0] ? rsn : "-");
        }
    } else if (strcmp(act, "closed") == 0 || strcmp(act, "error") == 0) {
        bool is_err = (strcmp(act, "error") == 0);
        vs_lock();
        apply_pending_vs_reset_locked();
        bool matched = botbod_vs_on_remote_closed_or_error(&s_vs_sm, sid, is_err, false);
        if (matched) {
            vs_restore_default_prebuf_locked();
            vs_sync_atomics_locked();
        }
        vs_unlock();
        if (matched) {
            voice_tx_purge_pending_pcm();
            stop_audio_playback_for_voice_session(true);
            if (!botbod_ui_has_approval() && botbod_app_get_mood() != 4u) {
                botbod_app_set_mood(0u);
            }
            if (is_err) {
                if (strstr(rsn, "UNSUPPORTED_CAPABILITY") != NULL) {
                    /* 能力清单已漂移时立即向中枢重拉 bot.list，下一次短按即可无缝回退单回合 */
                    send_bot_list_request();
                }
                show_hub_error_to_user("VOICE_SESSION_ERROR", rsn);
            } else {
                botbod_ui_show_toast(bb_tr(BB_STR_TOAST_LIVE_VOICE_OFF));
                ESP_LOGI(TAG, "远端已关闭实时语音通话 voice.session(closed, sid=%s, reason=%s)",
                         sid, rsn[0] ? rsn : "-");
            }
        }
    }
    cJSON_Delete(root);
    return true;
}

/* 解析中枢下发的 proactive.notice 主动消息与夜间免打扰不亮屏门控 */
static bool try_handle_proactive_notice_frame(const char *data, int len) {
    cJSON *root = cJSON_ParseWithLength(data, (size_t)len);
    if (!root) {
        return false;
    }
    const cJSON *j_type = cJSON_GetObjectItemCaseSensitive(root, "type");
    const cJSON *j_payload = cJSON_GetObjectItemCaseSensitive(root, "payload");
    if (!cJSON_IsString(j_type) || !j_type->valuestring ||
        strcmp(j_type->valuestring, "proactive.notice") != 0 ||
        !cJSON_IsObject(j_payload)) {
        cJSON_Delete(root);
        return false;
    }

    const cJSON *j_nid = cJSON_GetObjectItemCaseSensitive(j_payload, "notice_id");
    const cJSON *j_jid = cJSON_GetObjectItemCaseSensitive(j_payload, "job_id");
    const cJSON *j_cid = cJSON_GetObjectItemCaseSensitive(j_payload, "command_id");
    const cJSON *j_cat = cJSON_GetObjectItemCaseSensitive(j_payload, "category");
    const cJSON *j_urg = cJSON_GetObjectItemCaseSensitive(j_payload, "urgency");
    const cJSON *j_ttl = cJSON_GetObjectItemCaseSensitive(j_payload, "title");
    const cJSON *j_sum = cJSON_GetObjectItemCaseSensitive(j_payload, "summary");
    const cJSON *j_sil = cJSON_GetObjectItemCaseSensitive(j_payload, "silent_only");
    const cJSON *j_wak = cJSON_GetObjectItemCaseSensitive(j_payload, "wake_screen");
    const cJSON *j_bdg = cJSON_GetObjectItemCaseSensitive(j_payload, "badge_count");
    const cJSON *j_gen = cJSON_GetObjectItemCaseSensitive(j_payload, "generation");

    botbod_proactive_notice_t notice;
    memset(&notice, 0, sizeof(notice));
    if (cJSON_IsString(j_nid) && j_nid->valuestring) {
        net_copy_cstr(notice.notice_id, sizeof(notice.notice_id), j_nid->valuestring);
    }
    if (cJSON_IsString(j_jid) && j_jid->valuestring) {
        net_copy_cstr(notice.job_id, sizeof(notice.job_id), j_jid->valuestring);
    }
    if (cJSON_IsString(j_cid) && j_cid->valuestring) {
        net_copy_cstr(notice.command_id, sizeof(notice.command_id), j_cid->valuestring);
    }
    net_copy_cstr(notice.category, sizeof(notice.category),
                  (cJSON_IsString(j_cat) && j_cat->valuestring && j_cat->valuestring[0])
                      ? j_cat->valuestring
                      : "proactive");
    net_copy_cstr(notice.urgency, sizeof(notice.urgency),
                  (cJSON_IsString(j_urg) && j_urg->valuestring && j_urg->valuestring[0])
                      ? j_urg->valuestring
                      : "normal");
    if (cJSON_IsString(j_ttl) && j_ttl->valuestring) {
        net_copy_cstr(notice.title, sizeof(notice.title), j_ttl->valuestring);
    }
    if (cJSON_IsString(j_sum) && j_sum->valuestring) {
        net_copy_cstr(notice.summary, sizeof(notice.summary), j_sum->valuestring);
    }
    notice.silent_only = cJSON_IsBool(j_sil) ? cJSON_IsTrue(j_sil) : false;
    notice.wake_screen = cJSON_IsBool(j_wak) ? cJSON_IsTrue(j_wak) : !notice.silent_only;
    if (cJSON_IsNumber(j_bdg) && j_bdg->valuedouble >= 0) {
        notice.badge_count = (uint32_t)j_bdg->valuedouble;
    } else {
        notice.badge_count = botbod_ui_menu_get_proactive_badge_count() + 1u;
    }
    if (cJSON_IsNumber(j_gen) && j_gen->valuedouble >= 0) {
        notice.generation = (uint32_t)j_gen->valuedouble;
    }
    notice.unread = (notice.badge_count > 0u);

    bool local_dnd = botbod_app_get_dnd();
    bool screen_asleep = botbod_board_is_display_asleep();
    botbod_proactive_policy_t policy;
    memset(&policy, 0, sizeof(policy));
    botbod_proactive_eval_policy(&notice, local_dnd, screen_asleep, &policy);

    /* 严守硬红线：
     * 1. silent_only==true 或本地夜间免打扰开启时，绝不触发语音播报；
     * 2. wake_screen==false 且屏幕处于休眠状态时，绝不调用 botbod_app_poke_activity() 唤醒屏幕。 */
    if (policy.allow_wake_screen) {
        botbod_app_poke_activity();
    }

    bool can_touch_ui_now = (!screen_asleep || policy.allow_wake_screen);
    botbod_ui_menu_set_proactive_notice(&notice, can_touch_ui_now);

    if (notice.title[0] != '\0' || notice.summary[0] != '\0') {
        char hist_line[BOTBOD_TITLE_MAX + BOTBOD_SUMMARY_MAX + 8];
        if (notice.title[0] != '\0' && notice.summary[0] != '\0') {
            snprintf(hist_line, sizeof(hist_line), "%s: %s", notice.title, notice.summary);
        } else {
            net_copy_cstr(hist_line, sizeof(hist_line),
                          notice.summary[0] ? notice.summary : notice.title);
        }
        botbod_utf8_trim_tail_inplace(hist_line, sizeof(hist_line));
        botbod_ui_menu_record_chat(false, hist_line);
    }

    send_proactive_notice_ui_state(&notice, &policy);
    ESP_LOGI(TAG,
             "收到主动通知 proactive.notice (id=%s, cat=%s, urg=%s, badge=%lu, silent=%d, wake=%d, dnd=%d, asleep=%d, woken=%d)",
             notice.notice_id[0] ? notice.notice_id : "-",
             notice.category, notice.urgency,
             (unsigned long)notice.badge_count,
             notice.silent_only ? 1 : 0, notice.wake_screen ? 1 : 0,
             local_dnd ? 1 : 0, screen_asleep ? 1 : 0,
             policy.allow_wake_screen ? 1 : 0);
    cJSON_Delete(root);
    return true;
}

static void handle_ws_text_frame(const char *data, int len) {
    if (!s_rx_env || !data || len <= 0) {
        return;
    }
    if (bbp_envelope_decode(data, (size_t)len, s_rx_env) != BBP_OK) {
        if (!try_handle_bot_list_frame(data, len) &&
            !try_handle_avatar_cue_frame(data, len) &&
            !try_handle_approval_ack_or_revoke_frame(data, len) &&
            !try_handle_audio_config_frame(data, len) &&
            !try_handle_voice_session_frame(data, len) &&
            !try_handle_proactive_notice_frame(data, len)) {
            (void)try_handle_error_frame(data, len);
        }
        return;
    }
    bbp_client_apply_inbound(s_bbp_ctx, s_rx_env);

    switch (s_rx_env->type) {
    case BBP_MSG_TURN_ACK:
        if (s_arx_mutex && xSemaphoreTake(s_arx_mutex, pdMS_TO_TICKS(10)) == pdTRUE) {
            const char *ack_tid = s_rx_env->payload.turn_ack.turn_id;
            if (botbod_audio_rx_gate_on_new_stream_id(&s_arx_gate, 0u, ack_tid) &&
                ack_tid[0] != '\0') {
                net_copy_cstr(s_arx_expected_msg_id, sizeof(s_arx_expected_msg_id), ack_tid);
            }
            xSemaphoreGive(s_arx_mutex);
        }
        ESP_LOGI(TAG, "中枢已受理语音回合 (turn=%s, bot=%s, accepted=%d)",
                 s_rx_env->payload.turn_ack.turn_id,
                 s_rx_env->payload.turn_ack.bot_id,
                 s_rx_env->payload.turn_ack.accepted ? 1 : 0);
        break;
    case BBP_MSG_APPROVAL_REQUEST: {
        const bbp_approval_request_t *r = &s_rx_env->payload.approval_request;
        if (!s_ws_approval_tmp) {
            break;
        }
        botbod_ui_approval_item_t *item = s_ws_approval_tmp;
        memset(item, 0, sizeof(*item));
        net_copy_cstr(item->approval_id, sizeof(item->approval_id), r->approval_id);
        net_copy_cstr(item->interaction_id, sizeof(item->interaction_id), r->interaction_id);
        net_copy_cstr(item->nonce_token, sizeof(item->nonce_token), r->nonce_token);
        net_copy_cstr(item->bot_id, sizeof(item->bot_id), r->bot_id);
        net_copy_cstr(item->action, sizeof(item->action), r->action);
        net_copy_cstr(item->title, sizeof(item->title), r->title);
        net_copy_cstr(item->summary, sizeof(item->summary), r->summary);
        const char *risk_str = "high";
        if (r->risk_level == BBP_RISK_CRITICAL) risk_str = "critical";
        else if (r->risk_level == BBP_RISK_MEDIUM) risk_str = "medium";
        else if (r->risk_level == BBP_RISK_LOW) risk_str = "low";
        snprintf(item->risk_level, sizeof(item->risk_level), "%s", risk_str);
        item->ttl_seconds = (int)r->ttl_seconds;
        item->deadline_ms = now_ms() + (uint64_t)r->ttl_seconds * 1000ULL;
        item->option_count = r->option_count < BOTBOD_OPTIONS_MAX ? r->option_count : BOTBOD_OPTIONS_MAX;
        item->has_remote_options = (item->option_count >= 2u);
        for (size_t i = 0; i < item->option_count; ++i) {
            net_copy_cstr(item->options[i], sizeof(item->options[i]), r->options[i]);
        }
        if (botbod_net_is_voice_session_active()) {
            /* 高危审批抢占：立即挂断实时语音通话，严禁审批等待期间后台继续录音上传 */
            botbod_net_close_voice_session("approval_preempt");
        }
        botbod_app_poke_activity();
        botbod_ui_enqueue_approval(item);
        botbod_app_set_mood(4u);
        break;
    }
    case BBP_MSG_TURN_DELTA: {
        const char *tid = s_rx_env->payload.turn_delta.turn_id;
        const char *delta = s_rx_env->payload.turn_delta.text_delta;
        bool is_final_chunk = s_rx_env->payload.turn_delta.final_chunk;
        bool allow_delta = true;
        if (s_arx_mutex && xSemaphoreTake(s_arx_mutex, pdMS_TO_TICKS(10)) == pdTRUE) {
            allow_delta = botbod_audio_rx_gate_on_new_stream_id(&s_arx_gate, 0u, tid);
            if (allow_delta && tid && tid[0] != '\0') {
                net_copy_cstr(s_arx_expected_msg_id, sizeof(s_arx_expected_msg_id), tid);
                net_copy_cstr(s_arx_msg_id, sizeof(s_arx_msg_id), tid);
            }
            xSemaphoreGive(s_arx_mutex);
        }
        if (!allow_delta) {
            /* 已被用户按停的旧回合滞后 delta：绝不解锁音频门控，也不恢复旧字幕或播报情绪 */
            break;
        }
        botbod_app_poke_activity();
        botbod_app_set_mood(3u);
        if (strcmp(s_stream_sub_turn_id, tid) != 0) {
            net_copy_cstr(s_stream_sub_turn_id, sizeof(s_stream_sub_turn_id), tid);
            s_stream_sub_buf[0] = '\0';
        }
        if (delta && delta[0] != '\0') {
            size_t cur_len = strlen(s_stream_sub_buf);
            size_t add_len = strlen(delta);
            const size_t max_len = sizeof(s_stream_sub_buf) - 1u;
            /* 若上游在 final_chunk=true 末包下发完整汇总文本，则直接覆盖而非重复追加 */
            bool is_full_summary =
                is_final_chunk && cur_len > 0u && add_len >= cur_len &&
                (strncmp(delta, s_stream_sub_buf, cur_len) == 0 ||
                 strstr(delta, s_stream_sub_buf) != NULL);
            if (is_full_summary) {
                if (add_len >= max_len) {
                    const char *tail = delta + (add_len - max_len);
                    while (*tail && (((unsigned char)*tail & 0xC0u) == 0x80u)) {
                        tail++;
                    }
                    net_copy_cstr(s_stream_sub_buf, sizeof(s_stream_sub_buf), tail);
                } else {
                    net_copy_cstr(s_stream_sub_buf, sizeof(s_stream_sub_buf), delta);
                }
            } else if (add_len >= max_len) {
                /* 极长单块 delta：按 UTF-8 起始字节边界截取尾部可读片段 */
                const char *tail = delta + (add_len - max_len);
                while (*tail && (((unsigned char)*tail & 0xC0u) == 0x80u)) {
                    tail++;
                }
                net_copy_cstr(s_stream_sub_buf, sizeof(s_stream_sub_buf), tail);
            } else {
                if (cur_len + add_len > max_len) {
                    size_t drop = (cur_len + add_len) - max_len;
                    while (drop < cur_len &&
                           (((unsigned char)s_stream_sub_buf[drop] & 0xC0u) == 0x80u)) {
                        drop++;
                    }
                    memmove(s_stream_sub_buf, s_stream_sub_buf + drop, cur_len - drop + 1u);
                    cur_len -= drop;
                }
                memcpy(s_stream_sub_buf + cur_len, delta, add_len + 1u);
                botbod_utf8_trim_tail_inplace(s_stream_sub_buf, sizeof(s_stream_sub_buf));
            }
            botbod_app_show_subtitle(s_stream_sub_buf);
        }
        break;
    }
    case BBP_MSG_TURN_DONE: {
        const char *done_tid = s_rx_env->payload.turn_done.turn_id;
        bool is_stopped_old_turn = false;
        if (done_tid[0] != '\0' && s_arx_mutex &&
            xSemaphoreTake(s_arx_mutex, pdMS_TO_TICKS(10)) == pdTRUE) {
            is_stopped_old_turn = botbod_audio_rx_gate_is_stopped_stream(&s_arx_gate, done_tid);
            if (!is_stopped_old_turn && s_arx_msg_id[0] == '\0') {
                net_copy_cstr(s_arx_msg_id, sizeof(s_arx_msg_id), done_tid);
            }
            xSemaphoreGive(s_arx_mutex);
        }
        /* 若异步音频环形缓冲仍在播放 AI 回复或正处于实时语音通话期，绝不将表情打回待机 */
        if (!botbod_ui_has_approval() && botbod_app_get_mood() != 4u &&
            !botbod_net_is_audio_rx_playing() && !botbod_net_is_voice_session_active()) {
            botbod_app_set_mood(0u);
        }
        s_stream_sub_turn_id[0] = '\0';
        s_stream_sub_buf[0] = '\0';
        if (is_stopped_old_turn) {
            break;
        }
        if (s_rx_env->payload.turn_done.has_final_text &&
            s_rx_env->payload.turn_done.final_text[0] != '\0') {
            botbod_app_show_subtitle(s_rx_env->payload.turn_done.final_text);
            botbod_ui_menu_record_chat(false, s_rx_env->payload.turn_done.final_text);
        } else if (s_rx_env->payload.turn_done.has_error ||
                   s_rx_env->payload.turn_done.finish_reason == BBP_FINISH_ERROR) {
            show_hub_error_to_user(s_rx_env->payload.turn_done.error.code,
                                   s_rx_env->payload.turn_done.error.message);
        }
        break;
    }
    case BBP_MSG_UI_CARD:
        botbod_app_poke_activity();
        if (botbod_app_get_mood() == 2u) {
            botbod_app_set_mood(0u);
        }
        botbod_app_show_subtitle(s_rx_env->payload.ui_card.body);
        botbod_ui_menu_record_chat(false, s_rx_env->payload.ui_card.body);
        break;
    case BBP_MSG_BOT_SWITCH:
        if (s_rx_env->payload.bot_switch.direction == BBP_SWITCH_RESULT &&
            s_rx_env->payload.bot_switch.has_active_bot_id) {
            const char *new_bot = s_rx_env->payload.bot_switch.active_bot_id;
            if (botbod_net_is_voice_session_active()) {
                bool bot_changed = false;
                vs_lock();
                (void)apply_pending_vs_reset_locked();
                if (s_vs_sm.state != BOTBOD_VS_IDLE &&
                    s_vs_sm.bot_id[0] != '\0' &&
                    strcmp(s_vs_sm.bot_id, new_bot) != 0) {
                    bot_changed = true;
                }
                vs_unlock();
                if (bot_changed) {
                    botbod_net_close_voice_session("remote_bot_switch");
                    if (!botbod_ui_has_approval() && botbod_app_get_mood() != 4u) {
                        botbod_app_set_mood(0u);
                    }
                    botbod_ui_show_toast(bb_tr(BB_STR_TOAST_LIVE_VOICE_OFF));
                }
            }
            botbod_ui_set_active_bot(new_bot, NULL);
            {
                char saved_bot[BOTBOD_BOT_ID_MAX + 1] = "";
                if (!botbod_net_nvs_get_str("bb_active_bot", saved_bot, sizeof(saved_bot)) ||
                    strcmp(saved_bot, new_bot) != 0) {
                    botbod_net_nvs_set_str("bb_active_bot", new_bot);
                }
            }
        }
        break;
    case BBP_MSG_DEVICE_INVOKE:
        handle_device_invoke(&s_rx_env->payload.device_invoke);
        break;
    default:
        break;
    }
}

static void handle_ws_binary_frame(const uint8_t *data, size_t len) {
    if (!data || len == 0u) {
        return;
    }
    bbp_audio_header_t ahdr;
    const uint8_t *payload = NULL;
    if (bbp_audio_frame_unpack(data, len, &ahdr, &payload) == BBP_OK &&
        ahdr.codec == BBP_CODEC_PCM16LE && (ahdr.payload_len > 0 || ahdr.end_of_stream)) {
        uint64_t t_rx_ms = now_ms();
        bool vs_active_now = atomic_load_explicit(&s_vs_active, memory_order_acquire);
        /* 实时语音通话按键打断屏障：等待 barge_in_acknowledged 期间精准丢弃在途旧回复尾包 */
        if (vs_active_now) {
            bool vs_allow_rx = true;
            bool became_gated = false;
            bool prev_gated = atomic_load_explicit(&s_vs_echo_gated, memory_order_acquire);
            vs_lock();
            (void)apply_pending_vs_reset_locked();
            vs_allow_rx = botbod_vs_allow_downlink_audio(&s_vs_sm, t_rx_ms);
            if (vs_allow_rx && ahdr.payload_len > 0u &&
                botbod_board_get_speaker_enabled() && botbod_board_get_volume() > 0) {
                botbod_vs_note_downlink_audio_rx(&s_vs_sm, t_rx_ms);
                became_gated = (!prev_gated && s_vs_sm.echo_gated_now);
            }
            vs_sync_atomics_locked();
            vs_unlock();
            if (!vs_allow_rx) {
                return;
            }
            if (became_gated) {
                voice_tx_purge_pending_pcm();
            }
        }
        /* 停声屏蔽门控：用户按停后在途旧音频帧一律丢弃，严防旧音频复播；单回合放行时确保 s_arx_msg_id 非空 */
        bool allow_frame = true;
        uint32_t cur_gen = (uint32_t)atomic_load_explicit(&s_arx_gen, memory_order_acquire);
        if (s_arx_mutex && xSemaphoreTake(s_arx_mutex, pdMS_TO_TICKS(10)) == pdTRUE) {
            allow_frame = botbod_audio_rx_gate_allow_frame(&s_arx_gate, cur_gen,
                                                           ahdr.end_of_stream, now_ms());
            if (allow_frame) {
                if (vs_active_now) {
                    /* 实时语音流不伪造匿名单回合编号，防止误发单回合 audio.progress/audio.played */
                    s_arx_msg_id[0] = '\0';
                } else if (s_arx_msg_id[0] == '\0') {
                    if (s_arx_expected_msg_id[0] != '\0') {
                        net_copy_cstr(s_arx_msg_id, sizeof(s_arx_msg_id), s_arx_expected_msg_id);
                    } else {
                        snprintf(s_arx_msg_id, sizeof(s_arx_msg_id), "rx-%lu-%lu",
                                 (unsigned long)cur_gen, (unsigned long)(++s_arx_anon_seq));
                    }
                }
            }
            xSemaphoreGive(s_arx_mutex);
        }
        if (!allow_frame) {
            return;
        }
        /* 夜间免打扰模式静默屏蔽非紧急被动播报，但不影响物理审批弹窗与用户主动发起的实时语音通话 */
        if (!botbod_app_get_dnd() || botbod_app_get_mood() == 4u || vs_active_now) {
            botbod_app_poke_activity();
            if (!botbod_ui_has_approval() && botbod_app_get_mood() != 4u) {
                botbod_app_set_mood(3u);
            }
            if (!audio_rx_enqueue_pcm((const int16_t *)payload,
                                      ahdr.payload_len / 2u,
                                      ahdr.sample_rate_hz,
                                      ahdr.end_of_stream)) {
                /* 降级兜底：仅在 PSRAM 播放缓冲初始化失败时同步直写 */
                if (ahdr.payload_len > 0) {
                    botbod_board_audio_write_rate((const int16_t *)payload,
                                                  ahdr.payload_len / 2u,
                                                  ahdr.sample_rate_hz);
                }
                if (ahdr.end_of_stream && botbod_app_get_mood() == 3u) {
                    botbod_app_set_mood(0u);
                }
            }
        }
    }
}

static void ws_event_handler(void *arg, esp_event_base_t base,
                             int32_t event_id, void *event_data) {
    (void)base;
    uint32_t ev_gen = (uint32_t)(uintptr_t)arg;
    uintptr_t cur_task = (uintptr_t)xTaskGetCurrentTaskHandle();
    bool is_active_gen = (ev_gen != 0u && ev_gen == (uint32_t)atomic_load(&s_ws_active_gen));
    if (ev_gen != 0u &&
        (event_id == WEBSOCKET_EVENT_BEFORE_CONNECT || event_id == WEBSOCKET_EVENT_CONNECTED)) {
        atomic_store(&s_ws_entered_gen, ev_gen);
        if (is_active_gen) {
            atomic_store(&s_ws_task_handle, cur_task);
        }
    } else if (ev_gen != 0u && cur_task != 0u && cur_task == atomic_load(&s_ws_task_handle)) {
        atomic_store(&s_ws_entered_gen, ev_gen);
    }
    /* 仅调整 esp_websocket_client_task 自身优先级，防止 send 失败在 bb_voice_tx 上下文误降语音发送线程 */
    bool is_ws_task = (cur_task != 0u && cur_task == atomic_load(&s_ws_task_handle));
    if (is_ws_task &&
        (event_id == WEBSOCKET_EVENT_BEFORE_CONNECT ||
         event_id == WEBSOCKET_EVENT_ERROR ||
         event_id == WEBSOCKET_EVENT_DISCONNECTED ||
         event_id == WEBSOCKET_EVENT_CLOSED)) {
        vTaskPrioritySet(NULL, BOTBOD_WS_HANDSHAKE_TASK_PRIO);
    }
    if (!is_active_gen) {
        return;
    }
    esp_websocket_event_data_t *ev = (esp_websocket_event_data_t *)event_data;
    switch (event_id) {
    case WEBSOCKET_EVENT_BEFORE_CONNECT:
        break;
    case WEBSOCKET_EVENT_CONNECTED:
        vTaskPrioritySet(NULL, BOTBOD_WS_ACTIVE_TASK_PRIO);
        atomic_store(&s_ws_connected_since_ms, (uint_fast64_t)now_ms());
        atomic_store(&s_ws_disconnected_ms, 0u);
        atomic_store(&s_ws_last_err_http, 0);
        atomic_store(&s_ws_last_err_handshake, false);
        atomic_store(&s_ws_connected_evt_pending, true);
        atomic_store(&s_ws_connected, true);
        atomic_store(&s_ws_consec_errors, 0);
        atomic_store(&s_voice_turn_reset_pending, true);
        atomic_store_explicit(&s_vs_active, false, memory_order_release);
        atomic_store_explicit(&s_vs_open, false, memory_order_release);
        atomic_store_explicit(&s_vs_echo_gated, false, memory_order_release);
        atomic_store_explicit(&s_vs_clear_rejected_pending, true, memory_order_release);
        atomic_store_explicit(&s_vs_reset_pending, true, memory_order_release);
        atomic_store_explicit(&s_hub_supports_audio_telemetry, false, memory_order_release);
        atomic_store_explicit(&s_arx_gen, 0u, memory_order_release);
        audio_telem_reset();
        botbod_net_stop_audio_playback();
        (void)botbod_ui_revoke_submitting_approval();
        botbod_ws_reasm_reset(&s_ws_reasm);
        if (s_bbp_ctx) {
            bbp_client_set_online(s_bbp_ctx, true);
        }
        send_device_manifest();
        send_bot_list_request();
        send_wardrobe_catalog_request();
        break;
    case WEBSOCKET_EVENT_ERROR: {
        /* 严禁在 WebSocket 事件回调中争抢 s_net_tx_mutex，改以原子标记延迟清空语音回合，彻底杜绝双向锁序死锁 */
        atomic_store(&s_ws_connected, false);
        atomic_store(&s_voice_turn_reset_pending, true);
        atomic_store_explicit(&s_vs_active, false, memory_order_release);
        atomic_store_explicit(&s_vs_open, false, memory_order_release);
        atomic_store_explicit(&s_vs_echo_gated, false, memory_order_release);
        atomic_store_explicit(&s_vs_reset_pending, true, memory_order_release);
        atomic_store_explicit(&s_hub_supports_audio_telemetry, false, memory_order_release);
        audio_telem_reset();
        (void)botbod_ui_revoke_submitting_approval();
        botbod_ws_reasm_reset(&s_ws_reasm);
        int http_code = ev ? ev->error_handle.esp_ws_handshake_status_code : 0;
        int err_type = ev ? (int)ev->error_handle.error_type : -1;
        bool is_hs_err = (ev && ev->error_handle.error_type == WEBSOCKET_ERROR_TYPE_HANDSHAKE);
        /* 上游 esp_websocket_client.c 仅在 TCP_TRANSPORT 错误时填充 errno/tls 字段，避免打印栈垃圾 */
        bool has_tcp_err = (ev && ev->error_handle.error_type == WEBSOCKET_ERROR_TYPE_TCP_TRANSPORT);
        int sock_errno = has_tcp_err ? ev->error_handle.esp_transport_sock_errno : 0;
        int tls_err = has_tcp_err ? (int)ev->error_handle.esp_tls_last_esp_err : 0;
        if (http_code > 0) {
            atomic_store(&s_ws_last_err_http, http_code);
        }
        if (is_hs_err) {
            atomic_store(&s_ws_last_err_handshake, true);
        }
        ESP_LOGW(TAG, "WSS 事件错误 (type=%d, http=%d, errno=%d, tls=0x%x)",
                 err_type, http_code, sock_errno, tls_err);
        int errs = atomic_fetch_add(&s_ws_consec_errors, 1) + 1;
        if (http_code == 401 || http_code == 403 || (is_hs_err && errs >= 2)) {
            ESP_LOGW(TAG, "WSS 握手异常 (http=%d, consec=%d)，通知网络任务按退避策略刷新令牌",
                     http_code, errs);
            atomic_store(&s_force_token_refresh, true);
            kick_activate_impl();
        }
        break;
    }
    case WEBSOCKET_EVENT_DISCONNECTED:
    case WEBSOCKET_EVENT_CLOSED:
        /* 仅做无锁原子状态回退，绝不在 client->lock 作用域内获取 s_net_tx_mutex；保留已入队本地缓存平稳播完尾句 */
        ESP_LOGW(TAG, "WSS 连接断开 (ev=%ld, op=0x%02x, len=%d)",
                 (long)event_id,
                 ev ? (unsigned)ev->op_code : 0u,
                 ev ? ev->data_len : 0);
        atomic_store(&s_ws_connected, false);
        atomic_store(&s_voice_turn_reset_pending, true);
        atomic_store_explicit(&s_vs_active, false, memory_order_release);
        atomic_store_explicit(&s_vs_open, false, memory_order_release);
        atomic_store_explicit(&s_vs_echo_gated, false, memory_order_release);
        atomic_store_explicit(&s_vs_reset_pending, true, memory_order_release);
        atomic_store_explicit(&s_hub_supports_audio_telemetry, false, memory_order_release);
        audio_telem_reset();
        (void)botbod_ui_revoke_submitting_approval();
        botbod_ws_reasm_reset(&s_ws_reasm);
        if (s_bbp_ctx) {
            bbp_client_set_online(s_bbp_ctx, false);
        }
        uint_fast64_t expected_disc = 0u;
        (void)atomic_compare_exchange_strong(&s_ws_disconnected_ms, &expected_disc,
                                             (uint_fast64_t)now_ms());
        atomic_store(&s_ws_needs_reap, true);
        kick_activate_impl();
        break;
    case WEBSOCKET_EVENT_DATA:
        if (ev) {
            botbod_ws_reasm_msg_t msg;
            botbod_ws_reasm_status_t st = botbod_ws_reasm_feed(
                &s_ws_reasm, ev->op_code, ev->fin, ev->payload_len,
                ev->payload_offset, (const uint8_t *)ev->data_ptr, ev->data_len, &msg);
            if (st == BOTBOD_WS_REASM_COMPLETE && msg.len > 0u) {
                if (msg.opcode == 0x01u) {
                    handle_ws_text_frame((const char *)msg.data, (int)msg.len);
                } else if (msg.opcode == 0x02u) {
                    handle_ws_binary_frame(msg.data, msg.len);
                }
            } else if (st == BOTBOD_WS_REASM_DROPPED) {
                ESP_LOGW(TAG, "WSS 多片下行帧超限或偏移异常，已安全丢弃并等待复位 (op=0x%02x, len=%d, off=%d)",
                         (unsigned)ev->op_code, ev->payload_len, ev->payload_offset);
            }
        }
        break;
    default:
        break;
    }
}

static void ensure_ws_started(void) {
    if (!atomic_load(&s_wifi_connected) || !is_provisioned_impl()) {
        return;
    }
    net_tx_lock();
    bool already_started = (s_ws != NULL);
    char node_id_snap[BOTBOD_NODE_ID_MAX + 1];
    net_copy_cstr(node_id_snap, sizeof(node_id_snap), s_node_id);
    net_tx_unlock();
    if (already_started) {
        return;
    }

    char hub_url[BOTBOD_HUB_URL_MAX] = "";
    char access_tok[256] = "";
    char ws_url[320] = "";
    if (!botbod_net_nvs_get_str(BOTBOD_NVS_HUB_URL, hub_url, sizeof(hub_url)) ||
        !botbod_net_nvs_get_str(BOTBOD_NVS_ACCESS_TOK, access_tok, sizeof(access_tok)) ||
        !botbod_build_bbp_ws_url(hub_url, ws_url, sizeof(ws_url))) {
        net_wipe_mem(access_tok, sizeof(access_tok));
        ESP_LOGW(TAG, "缺少有效中枢地址或访问令牌，按退避延后重试建连");
        botbod_net_retry_on_ws_closed(&s_net_retry, now_ms(), 0, false, false, 1);
        return;
    }

    static char s_ws_headers[512];
    snprintf(s_ws_headers, sizeof(s_ws_headers),
             "Authorization: Bearer %s\r\nX-BotBod-Device-Id: %s\r\nX-BBP-Version: 1.0\r\n",
             access_tok, node_id_snap);
    net_wipe_mem(access_tok, sizeof(access_tok));

    /* 按目标中枢属局域网还是跨网公网自动匹配起播与再蓄水基线，同时放宽跨洋长连接超时与保活 */
    bool is_wan = botbod_audio_is_wan_ws_url(ws_url);
    atomic_store_explicit(&s_ws_is_wan, is_wan, memory_order_release);
    botbod_audio_prebuf_cfg_t def_audio_cfg;
    botbod_audio_select_default_profile(ws_url, &def_audio_cfg);
    atomic_store_explicit(&s_arx_prebuf_ms, def_audio_cfg.prebuf_ms, memory_order_release);
    atomic_store_explicit(&s_arx_rebuf_ms, def_audio_cfg.rebuf_ms, memory_order_release);
    atomic_store_explicit(&s_arx_short_eos_immediate, def_audio_cfg.short_eos_immediate,
                          memory_order_release);

    uint32_t gen = ++s_ws_gen_seq;
    if (gen == 0u) {
        gen = ++s_ws_gen_seq;
    }
    char *task_name_slot = s_ws_task_name_slots[gen & 3u];
    snprintf(task_name_slot, sizeof(s_ws_task_name_slots[0]), "bb_ws_%lu",
             (unsigned long)(gen & 0xFFFFu));

    /* 关闭底层固定 5 秒盲目自动重连，改由 bb_net_bbp 统一执行指数退避与 401 停手，
     * 离线退避或鉴权停手期间立即退出任务释放 10 KB 内部 DRAM 栈。 */
    esp_websocket_client_config_t wcfg = {
        .uri = ws_url,
        .headers = s_ws_headers,
        .crt_bundle_attach = esp_crt_bundle_attach,
        .task_name = task_name_slot,
        .task_prio = BOTBOD_WS_HANDSHAKE_TASK_PRIO,
        .task_stack = BOTBOD_WS_CLIENT_TASK_STACK,
        .buffer_size = BOTBOD_WS_CLIENT_BUF_SIZE,
        .disable_auto_reconnect = true,
        .reconnect_timeout_ms = 20,
        .network_timeout_ms = is_wan ? 20000 : 12000,
        .ping_interval_sec = is_wan ? 20u : 15u,
        .pingpong_timeout_sec = is_wan ? 30 : 25,
        .keep_alive_enable = true,
        .keep_alive_idle = 15,
        .keep_alive_interval = 5,
        .keep_alive_count = 3,
    };
    esp_websocket_client_handle_t client = esp_websocket_client_init(&wcfg);
    net_wipe_mem(s_ws_headers, sizeof(s_ws_headers));
    if (!client) {
        ESP_LOGE(TAG, "初始化 WSS 客户端失败，稍后按退避重试");
        botbod_net_retry_on_ws_closed(&s_net_retry, now_ms(), 0, false, false, 1);
        return;
    }
    ESP_LOGI(TAG, "已按%s链路初始化下行音频缓冲 (prebuf=%lums, rebuf=%lums)",
             is_wan ? "公网跨网" : "局域网",
             (unsigned long)def_audio_cfg.prebuf_ms,
             (unsigned long)def_audio_cfg.rebuf_ms);
    esp_websocket_register_events(client, WEBSOCKET_EVENT_ANY, ws_event_handler,
                                  (void *)(uintptr_t)gen);

    ws_lifecycle_lock();
    bool installed = false;
    net_tx_lock();
    if (!s_ws && atomic_load(&s_wifi_connected) && is_provisioned_impl()) {
        s_ws = client;
        atomic_store(&s_ws_task_handle, 0u);
        atomic_store(&s_ws_active_gen, gen);
        snprintf(s_ws_active_task_name, sizeof(s_ws_active_task_name), "%s", task_name_slot);
        atomic_store(&s_ws_needs_reap, false);
        atomic_store(&s_ws_last_err_http, 0);
        atomic_store(&s_ws_last_err_handshake, false);
        atomic_store(&s_ws_connected_since_ms, 0u);
        atomic_store(&s_ws_disconnected_ms, 0u);
        atomic_store(&s_ws_connected_evt_pending, false);
        installed = true;
    }
    net_tx_unlock();

    if (installed) {
        esp_err_t st_err = esp_websocket_client_start(client);
        if (st_err != ESP_OK) {
            ESP_LOGE(TAG, "启动 WSS 客户端失败 (%s)，稍后按退避重试", esp_err_to_name(st_err));
            net_tx_lock();
            if (s_ws == client && (uint32_t)atomic_load(&s_ws_active_gen) == gen) {
                s_ws = NULL;
                atomic_store(&s_ws_active_gen, 0u);
                s_ws_active_task_name[0] = '\0';
            }
            net_tx_unlock();
            esp_websocket_client_destroy(client);
            ws_lifecycle_unlock();
            botbod_net_retry_on_ws_closed(&s_net_retry, now_ms(), 0, false, false, 1);
            return;
        }
        ws_lifecycle_unlock();
        ESP_LOGI(TAG, "正在建立纯自主 BBP-Lite/1.0 长连接: %s (node=%s, prio=%d)",
                 ws_url, node_id_snap, BOTBOD_WS_HANDSHAKE_TASK_PRIO);
    } else {
        ws_lifecycle_unlock();
        esp_websocket_client_destroy(client);
    }
}

static void wifi_event_handler(void *arg, esp_event_base_t base,
                               int32_t event_id, void *event_data) {
    (void)arg;
    (void)event_data;
    if (base == WIFI_EVENT && event_id == WIFI_EVENT_STA_DISCONNECTED) {
        bool was_up = atomic_exchange(&s_wifi_connected, false);
        xEventGroupClearBits(s_wifi_ev, WIFI_CONNECTED_BIT);
        if (was_up || atomic_load(&s_ws_active_gen) != 0u) {
            atomic_store(&s_ws_stop_for_wifi, true);
            kick_activate_impl();
        }
        esp_wifi_connect();
    } else if (base == IP_EVENT && event_id == IP_EVENT_STA_GOT_IP) {
        atomic_store(&s_wifi_connected, true);
        xEventGroupSetBits(s_wifi_ev, WIFI_CONNECTED_BIT);
        atomic_store(&s_ws_stop_for_wifi, false);
        atomic_store(&s_wifi_got_ip_pending, true);
        atomic_store(&s_activate_reset_backoff, true);
        static bool s_sntp_started = false;
        if (!s_sntp_started) {
            s_sntp_started = true;
            setenv("TZ", "CST-8", 1);
            tzset();
            esp_sntp_config_t scfg = ESP_NETIF_SNTP_DEFAULT_CONFIG("ntp.aliyun.com");
            (void)esp_netif_sntp_init(&scfg);
        }
        botbod_softap_notify_wifi_got_ip();
        kick_activate_impl();
    }
}

static void sync_net_retry_events_on_net_task(void) {
    if (atomic_exchange(&s_retry_reset_cleared, false)) {
        botbod_net_retry_on_pairing_cleared(&s_net_retry, atomic_load(&s_ws_auth_stopped));
        s_auth_stopped_logged = false;
    }
    if (atomic_exchange(&s_retry_reset_token, false)) {
        botbod_net_retry_on_token_pair(
            &s_net_retry,
            (uint64_t)atomic_load(&s_token_pair_updated_ms),
            (int64_t)atomic_load(&s_token_pair_updated_ttl_s));
        s_auth_stopped_logged = false;
    }
    if (atomic_exchange(&s_wifi_got_ip_pending, false)) {
        botbod_net_retry_on_wifi_got_ip(&s_net_retry);
    }
    if (atomic_exchange(&s_ws_connected_evt_pending, false)) {
        botbod_net_retry_on_ws_connected(&s_net_retry);
    }
    if (atomic_exchange(&s_activate_reset_backoff, false)) {
        s_activate_next_ms = 0ULL;
        s_auth_stopped_logged = false;
    }
}

static void activate_and_connect_task(void *arg) {
    (void)arg;
    botbod_net_retry_init(&s_net_retry);
    if (s_token_expires_at_ms > 0) {
        s_net_retry.token_expires_ms = (uint64_t)s_token_expires_at_ms;
    }
    s_activate_next_ms = 0ULL;
    s_auth_stopped_logged = false;

    while (1) {
        botbod_softap_poll_auto_stop();
        sync_net_retry_events_on_net_task();

        bool wifi_up = atomic_load(&s_wifi_connected);
        if (atomic_exchange(&s_ws_stop_for_wifi, false) && !wifi_up) {
            stop_ws_safe();
        }
        if (atomic_exchange(&s_ws_needs_reap, false)) {
            int err_http = atomic_exchange(&s_ws_last_err_http, 0);
            bool err_hs = atomic_exchange(&s_ws_last_err_handshake, false);
            uint64_t conn_since = (uint64_t)atomic_exchange(&s_ws_connected_since_ms, 0u);
            uint64_t disc_ms = (uint64_t)atomic_exchange(&s_ws_disconnected_ms, 0u);
            uint64_t t_reap = now_ms();
            uint64_t end_ms = (disc_ms > 0ULL) ? disc_ms : t_reap;
            bool stable_sess = (conn_since > 0ULL && end_ms >= conn_since &&
                                (end_ms - conn_since) >= BOTBOD_WS_STABLE_SESSION_MS);
            int consec = atomic_load(&s_ws_consec_errors);
            stop_ws_safe_ex(true);
            t_reap = now_ms();
            if (atomic_load(&s_wifi_connected)) {
                botbod_net_retry_on_ws_closed(&s_net_retry, t_reap, err_http,
                                              stable_sess, err_hs, consec);
                if (!s_net_retry.refresh_needed && s_net_retry.ws_next_ms > t_reap) {
                    ESP_LOGW(TAG, "WSS 将在 %llu ms 后重试 (http=%d, stable=%d, backoff=%u)",
                             (unsigned long long)(s_net_retry.ws_next_ms - t_reap),
                             err_http, stable_sess ? 1 : 0,
                             (unsigned)s_net_retry.ws_backoff_idx);
                }
            }
        }
        if (atomic_load(&s_force_token_refresh) && !s_net_retry.auth_stopped) {
            int pend_http = atomic_exchange(&s_ws_last_err_http, 0);
            s_net_retry.refresh_needed = true;
            if (pend_http == 401 || pend_http == 403) {
                s_net_retry.refresh_auth_rejected = true;
            }
        }

        uint64_t t_now = now_ms();
        uint32_t act_wait_ms = 0u;
        bool prov_now = is_provisioned_impl();
        if (!prov_now) {
            if (s_activate_next_ms == 0ULL || t_now >= s_activate_next_ms) {
                uint32_t backoff_ms = 0u;
                botbod_activate_result_t res = botbod_activate_step(&backoff_ms);
                t_now = now_ms();
                if (res == BOTBOD_ACT_RETRY_BACKOFF && backoff_ms > 0u) {
                    s_activate_next_ms = t_now + backoff_ms;
                    act_wait_ms = backoff_ms;
                } else {
                    s_activate_next_ms = 0ULL;
                    if (res == BOTBOD_ACT_AUTH_STOPPED && !s_auth_stopped_logged) {
                        s_auth_stopped_logged = true;
                        ESP_LOGW(TAG, "自激活令牌鉴权失败 (401/403)，已停止自动重试，等待重新配网");
                    }
                    if (res == BOTBOD_ACT_MINT_OK) {
                        sync_net_retry_events_on_net_task();
                        prov_now = true;
                    }
                }
            } else {
                uint64_t rem = s_activate_next_ms - t_now;
                act_wait_ms = rem > 60000ULL ? 60000u : (uint32_t)rem;
            }
        }

        if (prov_now && atomic_load(&s_wifi_connected)) {
            bool was_prov = prov_now;
            maybe_refresh_expiring_tokens(&s_net_retry);
            sync_net_retry_events_on_net_task();
            t_now = now_ms();
            prov_now = is_provisioned_impl();
            if (prov_now && botbod_net_retry_can_connect_ws(&s_net_retry, t_now)) {
                ensure_ws_started();
            } else if (was_prov && !prov_now && s_activate_next_ms == 0ULL) {
                /* 刚刚因 401/403 清空失效令牌对：短延迟后由 botbod_activate_step 决定是否回退自激活或停手 */
                act_wait_ms = 200u;
            }
        }

        uint32_t wait_ms = botbod_net_retry_next_wait_ms(
            &s_net_retry, now_ms(),
            atomic_load(&s_wifi_connected),
            prov_now,
            atomic_load(&s_ws_active_gen) != 0u,
            act_wait_ms,
            botbod_softap_portal_is_active());
        xSemaphoreTake(s_act_sem, pdMS_TO_TICKS(wait_ms));
    }
}

void botbod_net_clear_pairing_and_reconnect(void) {
    clear_pairing_impl();
    nvs_erase_key_impl("bb_sdk_tok");
    nvs_erase_key_impl(BOTBOD_NVS_DEVICE_ID);
    botbod_prov_reset_state();
    kick_prov_activate_impl();
}

void botbod_net_request_restart(void) {
    request_restart_impl();
}

void botbod_net_kick_activate(void) {
    kick_prov_activate_impl();
}

bool botbod_net_is_wifi_connected(void) {
    return atomic_load(&s_wifi_connected);
}

bool botbod_net_is_ws_connected(void) {
    return atomic_load(&s_ws_connected);
}

bool botbod_net_is_voice_tx_busy(void) {
    return botbod_app_is_talking() ||
           atomic_load_explicit(&s_vs_active, memory_order_acquire) ||
           atomic_load_explicit(&s_vtx_busy, memory_order_acquire);
}

bool botbod_net_is_provisioned(void) {
    return is_provisioned_impl();
}

const char *botbod_net_get_node_id(void) {
    return s_node_id;
}

const char *botbod_net_get_fw_version(void) {
    return s_fw_version;
}

void botbod_net_get_hub_url(char *out, size_t cap) {
    if (!out || cap == 0) {
        return;
    }
    if (!s_hub_cache_mutex) {
        s_hub_cache_mutex = xSemaphoreCreateMutexStatic(&s_hub_cache_mutex_buf);
    }
    if (s_hub_cache_mutex) {
        xSemaphoreTake(s_hub_cache_mutex, portMAX_DELAY);
    }
    (void)botbod_utf8_copy(out, cap, s_cached_hub_url);
    if (s_hub_cache_mutex) {
        xSemaphoreGive(s_hub_cache_mutex);
    }
}

static bool s_prov_early_ready = false;

void botbod_net_prepare_prov_early(void) {
    if (s_prov_early_ready) {
        return;
    }
    if (!s_net_tx_mutex) {
        s_net_tx_mutex = xSemaphoreCreateMutexStatic(&s_net_tx_mutex_buf);
    }
    if (!s_ws_lifecycle_mutex) {
        s_ws_lifecycle_mutex = xSemaphoreCreateMutexStatic(&s_ws_lifecycle_mutex_buf);
    }
    if (!s_hub_cache_mutex) {
        s_hub_cache_mutex = xSemaphoreCreateMutexStatic(&s_hub_cache_mutex_buf);
    }
    if (!s_vs_mutex) {
        s_vs_mutex = xSemaphoreCreateMutexStatic(&s_vs_mutex_buf);
        botbod_vs_reset(&s_vs_sm, true);
    }
    char init_hub[BOTBOD_HUB_URL_MAX] = "";
    if (botbod_net_nvs_get_str(BOTBOD_NVS_HUB_URL, init_hub, sizeof(init_hub))) {
        hub_cache_update(init_hub);
    } else {
        hub_cache_update("");
    }
    uint8_t mac[6] = {0};
    esp_read_mac(mac, ESP_MAC_WIFI_STA);
    snprintf(s_node_id, sizeof(s_node_id), "bb-175c-%02x%02x%02x", mac[3], mac[4], mac[5]);

    /* 若此前串口配网已绑定自定义 device_id，则优先使用持久化 ID 保证与 bbsdk_ 一致 */
    char saved_did[BOTBOD_NODE_ID_MAX + 1] = "";
    if (botbod_net_nvs_get_str(BOTBOD_NVS_DEVICE_ID, saved_did, sizeof(saved_did)) &&
        botbod_validate_device_id(saved_did)) {
        snprintf(s_node_id, sizeof(s_node_id), "%s", saved_did);
    }

    const esp_app_desc_t *desc = esp_app_get_description();
    if (desc && desc->version[0]) {
        net_copy_cstr(s_fw_version, sizeof(s_fw_version), desc->version);
    }

    botbod_prov_early_init();
    botbod_prov_set_ops(&k_esp32_prov_ops);
    s_prov_early_ready = true;
}

void botbod_net_bbp_init(void) {
    botbod_net_prepare_prov_early();

    s_wifi_ev = xEventGroupCreate();
    s_act_sem = xSemaphoreCreateBinary();

    /* 在 PSRAM 分配大尺寸 BBP-Lite 协议上下文，零主栈占用 */
    s_bbp_ctx = heap_caps_calloc(1, sizeof(bbp_client_ctx_t), MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    s_bbp_slots = heap_caps_calloc(4, sizeof(bbp_queue_item_t), MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    s_tx_env = heap_caps_calloc(1, sizeof(bbp_envelope_t), MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    s_rx_env = heap_caps_calloc(1, sizeof(bbp_envelope_t), MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    s_json_scratch = heap_caps_calloc(1, 8192u, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    s_ws_reasm_buf = heap_caps_calloc(1, BOTBOD_WS_REASM_CAP,
                                      MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    s_ws_approval_tmp = heap_caps_calloc(1, sizeof(botbod_ui_approval_item_t),
                                         MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    s_ws_bots_tmp = heap_caps_calloc(BOTBOD_MAX_BOTS, sizeof(botbod_ui_bot_entry_t),
                                     MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    s_vtx_ring = heap_caps_calloc(BOTBOD_VOICE_TX_QUEUE_CAP, sizeof(ws_voice_tx_item_t),
                                  MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    s_vtx_cur = heap_caps_calloc(1, sizeof(ws_voice_tx_item_t),
                                 MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    s_vtx_batch_pcm = heap_caps_calloc(BOTBOD_VOICE_TX_BATCH_FRAMES * BOTBOD_VOICE_TX_MAX_SAMPLES,
                                       sizeof(int16_t),
                                       MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    s_vtx_frame_buf = heap_caps_calloc(1, BOTBOD_VOICE_TX_FRAME_BUF_CAP,
                                       MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    s_vtx_mutex = xSemaphoreCreateMutexStatic(&s_vtx_mutex_buf);
    s_vtx_sem = xSemaphoreCreateCounting(BOTBOD_VOICE_TX_QUEUE_CAP + 4u, 0u);
    s_audio_telem_mutex = xSemaphoreCreateMutexStatic(&s_audio_telem_mutex_buf);
    if (!s_vs_mutex) {
        s_vs_mutex = xSemaphoreCreateMutexStatic(&s_vs_mutex_buf);
    }
    vs_lock();
    botbod_vs_reset(&s_vs_sm, true);
    vs_sync_atomics_locked();
    vs_unlock();
    if (s_vtx_ring && s_vtx_cur && s_vtx_mutex && s_vtx_sem) {
        /* 优先级 6 高于 bb_lvgl(5) 与 bb_avatar(4)，确保 60ms 语音大包零饿死及时送达 */
        BaseType_t vtx_ok = xTaskCreate(voice_tx_task, "bb_voice_tx",
                                        BOTBOD_VOICE_TX_TASK_STACK, NULL, 6, NULL);
        if (vtx_ok != pdPASS) {
            ESP_LOGE(TAG, "创建 bb_voice_tx 语音异步发包任务失败，降级同步发包！");
            s_vtx_ring = NULL;
        }
    }
    /* 下行 128 KB PSRAM 防抖播放环形缓冲 + 独立高优 I2S 播报任务（优先级 6） */
    s_arx_ring = heap_caps_calloc(BOTBOD_AUDIO_RX_RING_SAMPLES, sizeof(int16_t),
                                  MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    s_arx_mutex = xSemaphoreCreateMutexStatic(&s_arx_mutex_buf);
    s_arx_sem = xSemaphoreCreateBinary();
    if (s_arx_ring && s_arx_mutex && s_arx_sem) {
        BaseType_t arx_ok = xTaskCreate(audio_play_task, "bb_audio_play",
                                        BOTBOD_AUDIO_RX_TASK_STACK, NULL, 6, NULL);
        if (arx_ok != pdPASS) {
            ESP_LOGE(TAG, "创建 bb_audio_play 下行播放任务失败，降级同步播报！");
            heap_caps_free(s_arx_ring);
            s_arx_ring = NULL;
        }
    }
    if (s_ws_reasm_buf) {
        botbod_ws_reasm_init(&s_ws_reasm, s_ws_reasm_buf, BOTBOD_WS_REASM_CAP);
    }
    if (s_bbp_ctx && s_bbp_slots) {
        char init_bot_id[BOTBOD_BOT_ID_MAX + 1] = "";
        botbod_ui_get_active_bot(init_bot_id, sizeof(init_bot_id), NULL, 0);
        bbp_client_init(s_bbp_ctx, s_bbp_slots, 4u, init_bot_id);
    }

    /* 若重启后已有持久化令牌，按记录 TTL 半衰期初始化续命定时器，避免永久跳过刷新 */
    if (is_provisioned_impl()) {
        int saved_ttl = 3600;
        botbod_net_nvs_get_int(BOTBOD_NVS_TOKEN_TTL, 3600, &saved_ttl);
        int64_t half_s = saved_ttl > 240 ? (int64_t)(saved_ttl / 2) : 120LL;
        s_token_expires_at_ms = (int64_t)now_ms() + half_s * 1000LL;
    }

    botbod_prov_early_init();
    botbod_prov_set_ops(&k_esp32_prov_ops);

    ESP_ERROR_CHECK(esp_netif_init());
    ESP_ERROR_CHECK(esp_event_loop_create_default());
    esp_netif_create_default_wifi_sta();

    wifi_init_config_t init_cfg = WIFI_INIT_CONFIG_DEFAULT();
    ESP_ERROR_CHECK(esp_wifi_init(&init_cfg));
    ESP_ERROR_CHECK(esp_event_handler_register(WIFI_EVENT, ESP_EVENT_ANY_ID, &wifi_event_handler, NULL));
    ESP_ERROR_CHECK(esp_event_handler_register(IP_EVENT, IP_EVENT_STA_GOT_IP, &wifi_event_handler, NULL));
    ESP_ERROR_CHECK(esp_wifi_set_mode(WIFI_MODE_STA));
    ESP_ERROR_CHECK(esp_wifi_start());
    /* 禁用 Wi-Fi 调制解调器省电，消除 50Hz 语音推流与高帧率屏幕并发时的抖动断连 */
    (void)esp_wifi_set_ps(WIFI_PS_NONE);

    char saved_ssid[BOTBOD_SSID_MAX + 1] = "";
    char saved_pass[BOTBOD_PASS_MAX + 1] = "";
    if (botbod_net_nvs_get_str(BOTBOD_NVS_WIFI_SSID, saved_ssid, sizeof(saved_ssid)) && saved_ssid[0]) {
        botbod_net_nvs_get_str(BOTBOD_NVS_WIFI_PASS, saved_pass, sizeof(saved_pass));
        apply_wifi_impl(saved_ssid, saved_pass);
    } else {
        /* 首次开机尚未配置家庭 Wi-Fi 时自动开启免插线手机配网热点 */
        botbod_softap_portal_start();
    }

    /* 自激活与令牌刷新任务直接执行 HTTPS TLS 1.3 握手与 NVS 落盘写 Flash，须位于内部 DRAM 且留足 10 KB 栈；
     * 优先级低于 bb_avatar(4) 与 bb_lvgl(5)，杜绝后台 TLS 握手抢占 60 FPS 动画渲染。 */
    BaseType_t net_ok = xTaskCreate(activate_and_connect_task, "bb_net_bbp", 10240, NULL,
                                    BOTBOD_NET_BBP_TASK_PRIO, NULL);
    if (net_ok != pdPASS) {
        ESP_LOGE(TAG, "创建 bb_net_bbp 内部栈任务失败！");
    }
}
