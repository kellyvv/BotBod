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
#define BOTBOD_WS_REASM_CAP             32768u
#define BOTBOD_WS_TX_INLINE_CAP         384u
#define BOTBOD_WS_SEND_TEXT_TIMEOUT_MS  3000u
#define BOTBOD_WS_SEND_AUDIO_TIMEOUT_MS 4000u
#define BOTBOD_WS_SEND_EOS_TIMEOUT_MS   3000u
#define BOTBOD_VOICE_TX_QUEUE_CAP       64u
#define BOTBOD_VOICE_TX_MAX_SAMPLES     320u
#define BOTBOD_VOICE_TX_BATCH_FRAMES    3u   /* 3x20ms=60ms(1920B>1440B MSS)，击碎 TCP Nagle+Delayed ACK 死锁 */
#define BOTBOD_VOICE_TX_FRAME_BUF_CAP   4112u
#define BOTBOD_VOICE_TX_TASK_STACK      5120u
#define BOTBOD_AUDIO_RX_RING_SAMPLES    196608u /* 384 KB PSRAM = 12.288 秒 @ 16 kHz 单声道跨洋公网防抖大水池 */
#define BOTBOD_AUDIO_RX_PREBUF_SAMPLES  8960u   /* 560 ms 抗公网/Cloudflare 抖动预缓冲（短句遇 EOS 立即开播） */
#define BOTBOD_AUDIO_RX_REBUF_SAMPLES   5120u   /* 320 ms 极端抖动欠载后的平滑再蓄水水线 */
#define BOTBOD_AUDIO_RX_CHUNK_SAMPLES   320u    /* 20 ms 稳态颗粒喂入 I2S 硬件 */
#define BOTBOD_AUDIO_RX_TASK_STACK      4096u

static EventGroupHandle_t s_wifi_ev = NULL;
static SemaphoreHandle_t s_act_sem = NULL;
static StaticSemaphore_t s_net_tx_mutex_buf;
static SemaphoreHandle_t s_net_tx_mutex = NULL;
static StaticSemaphore_t s_hub_cache_mutex_buf;
static SemaphoreHandle_t s_hub_cache_mutex = NULL;
static char s_cached_hub_url[BOTBOD_HUB_URL_MAX] = "";

static bool s_wifi_connected = false;
static atomic_bool s_ws_connected = ATOMIC_VAR_INIT(false);
static atomic_bool s_voice_turn_reset_pending = ATOMIC_VAR_INIT(false);
static atomic_int s_ws_inflight_tx = ATOMIC_VAR_INIT(0);
static char s_node_id[BOTBOD_NODE_ID_MAX + 1] = "bb-175c-default";
static char s_fw_version[32] = "0.3.0";
static int64_t s_token_expires_at_ms = 0;
static atomic_bool s_force_token_refresh = ATOMIC_VAR_INIT(false);
static atomic_int s_ws_consec_errors = ATOMIC_VAR_INIT(0);
static esp_timer_handle_t s_restart_timer = NULL;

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
} ws_voice_tx_kind_t;

typedef struct {
    uint8_t kind;
    bool eos;
    uint16_t samples;
    int16_t pcm[BOTBOD_VOICE_TX_MAX_SAMPLES];
} ws_voice_tx_item_t;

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
static atomic_bool s_arx_playing = ATOMIC_VAR_INIT(false);
static atomic_uint_fast32_t s_arx_underruns = ATOMIC_VAR_INIT(0u);
static atomic_uint_fast32_t s_arx_overflows = ATOMIC_VAR_INIT(0u);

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

static void stop_ws_safe(void) {
    esp_websocket_client_handle_t ws_to_stop = NULL;
    net_tx_lock();
    ws_to_stop = s_ws;
    s_ws = NULL;
    atomic_store(&s_ws_connected, false);
    atomic_store(&s_voice_turn_reset_pending, true);
    s_active_turn_id[0] = '\0';
    net_tx_unlock();

    if (ws_to_stop) {
        /* 等待锁外发送全部退出后再销毁句柄，覆盖 1500ms 发送超时，杜绝释放后使用与死锁 */
        for (int i = 0; i < 200 && atomic_load(&s_ws_inflight_tx) > 0; ++i) {
            vTaskDelay(pdMS_TO_TICKS(10));
        }
        esp_websocket_client_stop(ws_to_stop);
        esp_websocket_client_destroy(ws_to_stop);
    }
    botbod_ws_reasm_reset(&s_ws_reasm);
    if (s_bbp_ctx) {
        bbp_client_set_online(s_bbp_ctx, false);
    }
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
    atomic_store(&s_force_token_refresh, false);
    atomic_store(&s_ws_consec_errors, 0);
    stop_ws_safe();
    return true;
}

static bool set_token_pair_impl(const char *access_token, const char *refresh_token,
                                int64_t expires_in_s) {
    bool ok1 = botbod_net_nvs_set_str(BOTBOD_NVS_ACCESS_TOK, access_token);
    bool ok2 = botbod_net_nvs_set_str(BOTBOD_NVS_REFRESH_TOK, refresh_token);
    if (ok1 && ok2) {
        int64_t ttl_s = expires_in_s >= 120 ? expires_in_s : 3600;
        botbod_net_nvs_set_int(BOTBOD_NVS_TOKEN_TTL, (int)ttl_s);
        s_token_expires_at_ms = (int64_t)now_ms() + ttl_s * 1000LL;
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
    return s_wifi_connected;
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
} http_resp_acc_t;

static esp_err_t mint_http_event_cb(esp_http_client_event_t *evt) {
    http_resp_acc_t *acc = (http_resp_acc_t *)evt->user_data;
    if (evt->event_id == HTTP_EVENT_ON_DATA && acc && evt->data && evt->data_len > 0) {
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

/* 统一受控 HTTP 令牌请求（严格禁用自动重定向，杜绝认证头泄露至第三方主机） */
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
        .event_handler = mint_http_event_cb,
        .user_data = acc,
        .crt_bundle_attach = esp_crt_bundle_attach,
    };
    esp_http_client_handle_t client = esp_http_client_init(&hcfg);
    if (!client) {
        free(acc);
        return -1;
    }
    esp_http_client_set_header(client, "Authorization", auth_hdr);
    esp_http_client_set_header(client, "Content-Type", "application/json");
    esp_http_client_set_post_field(client, json_body, (int)strlen(json_body));

    esp_err_t err = esp_http_client_perform(client);
    int status = (err == ESP_OK) ? esp_http_client_get_status_code(client) : -1;
    esp_http_client_cleanup(client);

    if (status == 200 && acc->len > 0) {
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

static void maybe_refresh_expiring_tokens(void) {
    if (!s_wifi_connected || !is_provisioned_impl()) {
        return;
    }
    bool forced = atomic_exchange(&s_force_token_refresh, false);
    if (!forced) {
        if (s_token_expires_at_ms <= 0) {
            return;
        }
        int64_t remain_ms = s_token_expires_at_ms - (int64_t)now_ms();
        if (remain_ms > 120000LL) {
            return;
        }
    }
    char hub_url[BOTBOD_HUB_URL_MAX] = "";
    char refresh_tok[256] = "";
    if (!botbod_net_nvs_get_str(BOTBOD_NVS_HUB_URL, hub_url, sizeof(hub_url)) ||
        !botbod_net_nvs_get_str(BOTBOD_NVS_REFRESH_TOK, refresh_tok, sizeof(refresh_tok)) ||
        hub_url[0] == '\0' || refresh_tok[0] == '\0') {
        return;
    }

    char body[256];
    snprintf(body, sizeof(body), "{\"device_id\":\"%s\"}", s_node_id);
    char new_acc[256] = "";
    char new_ref[256] = "";
    int64_t exp_s = 3600;
    int status = post_token_endpoint(hub_url, "/device_token/refresh", refresh_tok, body,
                                     new_acc, sizeof(new_acc), new_ref, sizeof(new_ref), &exp_s);
    if (status == 200 && new_acc[0] && new_ref[0]) {
        set_token_pair_impl(new_acc, new_ref, exp_s);
        stop_ws_safe();
        ESP_LOGI(TAG, "访问令牌已自动轮转刷新 (forced=%d)，准备重连 BBP-Lite", forced ? 1 : 0);
    } else if (status == 401 || status == 403) {
        ESP_LOGW(TAG, "刷新令牌失效 (%d)，清空令牌对回退重新自激活", status);
        clear_pairing_impl();
    } else {
        /* 短暂网络波动：延后 30 秒再试，避免热点刷屏 */
        s_token_expires_at_ms = (int64_t)now_ms() + 150000LL;
    }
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
    .kick_activate = kick_activate_impl,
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
        m->capabilities.sensors = true;
        m->capabilities.camera = false;
        /* 诚实申报：当前未启用本地离线落盘缓存队列 */
        m->capabilities.offline_queue = false;

        m->has_guide = true;
        net_copy_cstr(m->guide, sizeof(m->guide),
                      is_en ? "BotBod ESP32-S3 Waveshare 1.75C Native Terminal (BBP-Lite/1.0)"
                            : "BotBod 纯自主 ESP32-S3 微雪 1.75C 原生终端（BBP-Lite/1.0）");

        /* 先经标准 libbbp_lite 编码，再在 payload 附加标准 BCP-47 lang 字段供中枢同步 */
        size_t out_len = 0u;
        if (bbp_envelope_encode(s_tx_env, s_json_scratch, 8192u, &out_len) == BBP_OK) {
            bool prepared_enriched = false;
            cJSON *root = cJSON_ParseWithLength(s_json_scratch, out_len);
            if (root) {
                cJSON *pl = cJSON_GetObjectItemCaseSensitive(root, "payload");
                if (cJSON_IsObject(pl)) {
                    cJSON_AddStringToObject(pl, "lang", cur_bcp47);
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
    if (!eos && (!pcm || samples == 0u)) {
        return;
    }
    ws_detached_tx_t start_tx = {0};
    esp_websocket_client_handle_t audio_ws = NULL;
    uint32_t audio_seq = 0u;
    uint32_t audio_ts = 0u;

    net_tx_lock();
    apply_pending_voice_reset_locked();
    /* 若持续监听期间网络刚重连恢复，且当前仍处于监听态，自动补发 turn.start 无缝续传 */
    if (!eos && atomic_load(&s_ws_connected) && s_active_turn_id[0] == '\0' &&
        botbod_app_is_talking()) {
        prepare_begin_voice_turn_locked(&start_tx);
    }
    /* 仅当存在有效活跃回合时发送音频帧，杜绝断连停录后残留孤立帧触发中枢状态机报错 */
    if (s_active_turn_id[0] != '\0') {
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
        slot->kind = (uint8_t)kind;
        slot->eos = eos;
        slot->samples = (uint16_t)samples;
        if (pcm && samples > 0u) {
            memcpy(slot->pcm, pcm, samples * sizeof(int16_t));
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

static void voice_tx_task(void *arg) {
    (void)arg;
    size_t batch_frames = 0u;
    size_t batch_samples = 0u;

    while (1) {
        (void)xSemaphoreTake(s_vtx_sem, pdMS_TO_TICKS(100));
        while (s_vtx_ring && s_vtx_cur && s_vtx_mutex) {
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
            } else if (s_vtx_cur->kind == WS_VTX_PCM) {
                if (s_vtx_batch_pcm && !s_vtx_cur->eos &&
                    s_vtx_cur->samples == BOTBOD_VOICE_TX_MAX_SAMPLES) {
                    memcpy(s_vtx_batch_pcm + batch_samples, s_vtx_cur->pcm,
                           (size_t)s_vtx_cur->samples * sizeof(int16_t));
                    batch_samples += (size_t)s_vtx_cur->samples;
                    batch_frames++;
                    /* 攒满 3 帧（60 ms = 1920 B > 1440 B MSS）即刻整包发送，彻底击碎 Nagle 延迟 */
                    if (batch_frames >= BOTBOD_VOICE_TX_BATCH_FRAMES) {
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
                    send_voice_pcm_now(s_vtx_cur->pcm, (size_t)s_vtx_cur->samples,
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
        if (!botbod_app_is_talking() && s_vtx_count == 0u) {
            atomic_store_explicit(&s_vtx_busy, false, memory_order_release);
        }
    }
}

void botbod_net_begin_voice_turn(void) {
    /* 用户主动按下语音键说话：立即抢话清空残留 AI 播报尾音 */
    botbod_net_stop_audio_playback();
    if (!voice_tx_enqueue(WS_VTX_BEGIN, NULL, 0u, false)) {
        send_voice_turn_begin_now();
    }
}

/* ---------------- PSRAM 下行音频异步播放环形缓冲与独立高优 I2S 任务 ---------------- */

void botbod_net_stop_audio_playback(void) {
    if (s_arx_mutex && xSemaphoreTake(s_arx_mutex, pdMS_TO_TICKS(20)) == pdTRUE) {
        s_arx_head = 0u;
        s_arx_tail = 0u;
        s_arx_count = 0u;
        s_arx_eos_seen = false;
        s_arx_last_push_ms = 0ULL;
        xSemaphoreGive(s_arx_mutex);
    }
    atomic_store_explicit(&s_arx_playing, false, memory_order_release);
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
    return (uint32_t)((cnt * 1000u) / 16000u);
}

static size_t audio_rx_push_16k_samples(const int16_t *pcm16k, size_t samples, bool eos) {
    if (!s_arx_ring || !s_arx_mutex || !s_arx_sem) {
        return 0u;
    }
    size_t written = 0u;
    int retries = 0;
    while (written < samples || (samples == 0u && eos)) {
        size_t chunk_written = 0u;
        if (xSemaphoreTake(s_arx_mutex, pdMS_TO_TICKS(15)) == pdTRUE) {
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
            }
            s_arx_last_push_ms = now_ms();
            atomic_store_explicit(&s_arx_playing, true, memory_order_release);
            xSemaphoreGive(s_arx_mutex);
            xSemaphoreGive(s_arx_sem);
        }
        if (written >= samples) {
            break;
        }
        if (chunk_written == 0u) {
            if (++retries > 12) {
                atomic_fetch_add(&s_arx_overflows, 1u);
                if (eos && xSemaphoreTake(s_arx_mutex, pdMS_TO_TICKS(10)) == pdTRUE) {
                    s_arx_eos_seen = true;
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

    while (1) {
        size_t avail = 0u;
        bool eos = false;
        uint64_t last_push = 0ULL;

        if (s_arx_mutex && xSemaphoreTake(s_arx_mutex, pdMS_TO_TICKS(20)) == pdTRUE) {
            avail = s_arx_count;
            eos = s_arx_eos_seen;
            last_push = s_arx_last_push_ms;
            if (avail > stream_peak_samples) {
                stream_peak_samples = (uint32_t)avail;
            }
            xSemaphoreGive(s_arx_mutex);
        }

        if (!stream_started) {
            if (avail == 0u && !eos) {
                atomic_store_explicit(&s_arx_playing, false, memory_order_release);
                (void)xSemaphoreTake(s_arx_sem, pdMS_TO_TICKS(80));
                continue;
            }
            /* 等待攒满跨洋公网抗抖动预缓冲水线（560 ms，再蓄水 320 ms；短句收到 EOS 立即开播，单包后超时 750 ms 兜底放行） */
            size_t target_prebuf = rebuffering ? BOTBOD_AUDIO_RX_REBUF_SAMPLES
                                               : BOTBOD_AUDIO_RX_PREBUF_SAMPLES;
            uint64_t age_ms = (last_push > 0ULL && now_ms() >= last_push) ? (now_ms() - last_push) : 0ULL;
            if (avail < target_prebuf && !eos && age_ms < 750ULL) {
                (void)xSemaphoreTake(s_arx_sem, pdMS_TO_TICKS(15));
                continue;
            }
            stream_started = true;
            rebuffering = false;
            consec_underruns = 0u;
            atomic_store_explicit(&s_arx_playing, true, memory_order_release);
            if (!botbod_ui_has_approval() && botbod_app_get_mood() != 4u) {
                botbod_app_set_mood(3u);
            }
        }

        size_t take = 0u;
        bool finished = false;
        if (s_arx_mutex && xSemaphoreTake(s_arx_mutex, pdMS_TO_TICKS(20)) == pdTRUE) {
            if (s_arx_count > 0u) {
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
                if (take < BOTBOD_AUDIO_RX_CHUNK_SAMPLES) {
                    memset(play_buf + take, 0,
                           (BOTBOD_AUDIO_RX_CHUNK_SAMPLES - take) * sizeof(int16_t));
                }
            } else {
                eos = s_arx_eos_seen;
                last_push = s_arx_last_push_ms;
                uint64_t idle_ms = (last_push > 0ULL && now_ms() >= last_push) ? (now_ms() - last_push) : 0ULL;
                if (eos || idle_ms >= 2400ULL) {
                    s_arx_eos_seen = false;
                    s_arx_last_push_ms = 0ULL;
                    finished = true;
                }
            }
            xSemaphoreGive(s_arx_mutex);
        }

        if (take > 0u) {
            consec_underruns = 0u;
            stream_played_samples += (uint32_t)take;
            (void)botbod_board_audio_write(play_buf, BOTBOD_AUDIO_RX_CHUNK_SAMPLES);
            continue;
        }

        if (finished) {
            /* 播报完全结束：补写 40 ms 静音冲刷 I2S DMA 尾音，消除收尾咔哒声后再退出说话态 */
            (void)botbod_board_audio_write(k_silence, BOTBOD_AUDIO_RX_CHUNK_SAMPLES);
            (void)botbod_board_audio_write(k_silence, BOTBOD_AUDIO_RX_CHUNK_SAMPLES);
            ESP_LOGI(TAG, "下行播报结束: played=%lums, peak_buf=%lums, underruns=%lu",
                     (unsigned long)(stream_played_samples / 16u),
                     (unsigned long)(stream_peak_samples / 16u),
                     (unsigned long)stream_underruns);
            stream_started = false;
            rebuffering = false;
            consec_underruns = 0u;
            stream_played_samples = 0u;
            stream_peak_samples = 0u;
            stream_underruns = 0u;
            atomic_store_explicit(&s_arx_playing, false, memory_order_release);
            if (!botbod_ui_has_approval() && botbod_app_get_mood() == 3u) {
                botbod_app_set_mood(0u);
            }
            continue;
        }

        /* 瞬时欠载：短暂让步 10 ms 等后续分片；若连续欠载 3 次且未见流尾，平滑再蓄水 320 ms 防电报机式卡顿 */
        atomic_fetch_add(&s_arx_underruns, 1u);
        stream_underruns++;
        consec_underruns++;
        if (consec_underruns >= 3u && !eos) {
            (void)botbod_board_audio_write(k_silence, BOTBOD_AUDIO_RX_CHUNK_SAMPLES);
            stream_started = false;
            rebuffering = true;
            consec_underruns = 0u;
            continue;
        }
        if (xSemaphoreTake(s_arx_sem, pdMS_TO_TICKS(10)) != pdTRUE) {
            (void)botbod_board_audio_write(k_silence, BOTBOD_AUDIO_RX_CHUNK_SAMPLES);
        }
    }
}

void botbod_net_push_voice_pcm(const int16_t *pcm, size_t samples, bool eos) {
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
            const cJSON *j_av = cJSON_GetObjectItemCaseSensitive(args, "avatar_pack");
            const cJSON *j_dnd = cJSON_GetObjectItemCaseSensitive(args, "dnd");
            const cJSON *j_lang = cJSON_GetObjectItemCaseSensitive(args, "lang");
            if (cJSON_IsNumber(j_br)) botbod_app_apply_setting_brightness((int)j_br->valuedouble);
            if (cJSON_IsNumber(j_slp)) botbod_app_apply_setting_sleep((int)j_slp->valuedouble);
            if (cJSON_IsNumber(j_vol)) botbod_app_apply_setting_volume((int)j_vol->valuedouble);
            if (cJSON_IsBool(j_spk)) botbod_app_apply_setting_speaker(cJSON_IsTrue(j_spk));
            if (cJSON_IsNumber(j_mg)) botbod_app_apply_setting_mic_gain((int)j_mg->valuedouble);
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
                     "\"mic_gain\":%d,\"avatar_pack\":\"%s\",\"dnd\":%s,\"lang\":\"%s\"}",
                     botbod_board_get_brightness(), botbod_app_get_sleep_sec(),
                     botbod_board_get_volume(),
                     botbod_board_get_speaker_enabled() ? "true" : "false",
                     botbod_board_get_mic_gain(),
                     botbod_avatar_get_pack(),
                     botbod_app_get_dnd() ? "true" : "false",
                     botbod_app_get_lang());
            ok = settings_ok;
        }
    } else if (strcmp(inv->command, "sensors.read") == 0 ||
               strcmp(inv->command, "botbod_read_sensors") == 0 ||
               strcmp(inv->command, "device.read_sensors") == 0 ||
               strcmp(inv->command, "read_sensors") == 0) {
        snprintf(res_json, sizeof(res_json),
                 "{\"brightness\":%d,\"sleep\":%d,\"volume\":%d,\"speaker\":%s,"
                 "\"mic_gain\":%d,\"wifi\":%s,\"avatar_pack\":\"%s\",\"dnd\":%s,\"lang\":\"%s\"}",
                 botbod_board_get_brightness(), botbod_app_get_sleep_sec(),
                 botbod_board_get_volume(),
                 botbod_board_get_speaker_enabled() ? "true" : "false",
                 botbod_board_get_mic_gain(),
                 s_wifi_connected ? "true" : "false",
                 botbod_avatar_get_pack(),
                 botbod_app_get_dnd() ? "true" : "false",
                 botbod_app_get_lang());
        ok = true;
    } else if (strcmp(inv->command, "device.speak") == 0 ||
               strcmp(inv->command, "display.subtitle") == 0) {
        const cJSON *j_txt = args ? cJSON_GetObjectItemCaseSensitive(args, "text") : NULL;
        if (cJSON_IsString(j_txt) && j_txt->valuestring) {
            botbod_app_poke_activity();
            botbod_app_show_subtitle(j_txt->valuestring);
            botbod_ui_menu_record_chat(false, j_txt->valuestring);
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
            if (!cJSON_IsString(j_id) || !j_id->valuestring || !j_id->valuestring[0]) {
                continue;
            }
            net_copy_cstr(s_ws_bots_tmp[cnt].id, sizeof(s_ws_bots_tmp[cnt].id), j_id->valuestring);
            const char *dn = (cJSON_IsString(j_name) && j_name->valuestring && j_name->valuestring[0])
                                 ? j_name->valuestring
                                 : j_id->valuestring;
            net_copy_cstr(s_ws_bots_tmp[cnt].display_name,
                          sizeof(s_ws_bots_tmp[cnt].display_name), dn);
            cnt++;
        }
        const char *active_id = (cJSON_IsString(j_active) && j_active->valuestring)
                                    ? j_active->valuestring
                                    : NULL;
        if (cnt > 0) {
            botbod_ui_update_bots(s_ws_bots_tmp, cnt, active_id);
            if (active_id && active_id[0] != '\0') {
                botbod_net_nvs_set_str("bb_active_bot", active_id);
            }
            ESP_LOGI(TAG, "已同步中枢真实智能体清单 (%u 个, active=%s)",
                     (unsigned)cnt, active_id ? active_id : "-");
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
    const char *code = (cJSON_IsString(j_code) && j_code->valuestring) ? j_code->valuestring : "";
    const char *msg = (cJSON_IsString(j_msg) && j_msg->valuestring) ? j_msg->valuestring : "";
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

static void handle_ws_text_frame(const char *data, int len) {
    if (!s_rx_env || !data || len <= 0) {
        return;
    }
    if (bbp_envelope_decode(data, (size_t)len, s_rx_env) != BBP_OK) {
        if (!try_handle_bot_list_frame(data, len) &&
            !try_handle_avatar_cue_frame(data, len)) {
            (void)try_handle_error_frame(data, len);
        }
        return;
    }
    bbp_client_apply_inbound(s_bbp_ctx, s_rx_env);

    switch (s_rx_env->type) {
    case BBP_MSG_TURN_ACK:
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
        botbod_app_poke_activity();
        botbod_ui_enqueue_approval(item);
        botbod_app_set_mood(4u);
        break;
    }
    case BBP_MSG_TURN_DELTA: {
        botbod_app_poke_activity();
        botbod_app_set_mood(3u);
        const char *tid = s_rx_env->payload.turn_delta.turn_id;
        const char *delta = s_rx_env->payload.turn_delta.text_delta;
        bool is_final_chunk = s_rx_env->payload.turn_delta.final_chunk;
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
    case BBP_MSG_TURN_DONE:
        /* 若异步音频环形缓冲仍在播放 AI 回复，保留 mood=3 待播报线程真正播完再退出 */
        if (!botbod_ui_has_approval() && botbod_app_get_mood() != 4u &&
            !botbod_net_is_audio_rx_playing()) {
            botbod_app_set_mood(0u);
        }
        s_stream_sub_turn_id[0] = '\0';
        s_stream_sub_buf[0] = '\0';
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
            botbod_ui_set_active_bot(s_rx_env->payload.bot_switch.active_bot_id, NULL);
            botbod_net_nvs_set_str("bb_active_bot", s_rx_env->payload.bot_switch.active_bot_id);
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
        /* 夜间免打扰模式静默屏蔽非紧急播报，但不影响物理审批弹窗 */
        if (!botbod_app_get_dnd() || botbod_app_get_mood() == 4u) {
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
    (void)arg;
    (void)base;
    esp_websocket_event_data_t *ev = (esp_websocket_event_data_t *)event_data;
    switch (event_id) {
    case WEBSOCKET_EVENT_CONNECTED:
        atomic_store(&s_ws_connected, true);
        atomic_store(&s_ws_consec_errors, 0);
        atomic_store(&s_voice_turn_reset_pending, true);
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
        botbod_ws_reasm_reset(&s_ws_reasm);
        int http_code = ev ? ev->error_handle.esp_ws_handshake_status_code : 0;
        int err_type = ev ? (int)ev->error_handle.error_type : -1;
        int sock_errno = ev ? ev->error_handle.esp_transport_sock_errno : 0;
        int tls_err = ev ? (int)ev->error_handle.esp_tls_last_esp_err : 0;
        ESP_LOGW(TAG, "WSS 事件错误 (type=%d, http=%d, errno=%d, tls=0x%x)",
                 err_type, http_code, sock_errno, tls_err);
        int errs = atomic_fetch_add(&s_ws_consec_errors, 1) + 1;
        if (http_code == 401 || http_code == 403 ||
            (ev && ev->error_handle.error_type == WEBSOCKET_ERROR_TYPE_HANDSHAKE && errs >= 2)) {
            ESP_LOGW(TAG, "WSS 握手异常 (http=%d, consec=%d)，触发立即轮转刷新令牌",
                     http_code, errs);
            atomic_store(&s_force_token_refresh, true);
            kick_activate_impl();
        }
        break;
    }
    case WEBSOCKET_EVENT_DISCONNECTED:
    case WEBSOCKET_EVENT_CLOSED:
        /* 仅做无锁原子状态回退，绝不在 client->lock 作用域内获取 s_net_tx_mutex */
        ESP_LOGW(TAG, "WSS 连接断开 (ev=%ld, op=0x%02x, len=%d)",
                 (long)event_id,
                 ev ? (unsigned)ev->op_code : 0u,
                 ev ? ev->data_len : 0);
        atomic_store(&s_ws_connected, false);
        atomic_store(&s_voice_turn_reset_pending, true);
        botbod_ws_reasm_reset(&s_ws_reasm);
        if (s_bbp_ctx) {
            bbp_client_set_online(s_bbp_ctx, false);
        }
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
    if (!s_wifi_connected || !is_provisioned_impl()) {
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
        return;
    }

    static char s_ws_headers[512];
    snprintf(s_ws_headers, sizeof(s_ws_headers),
             "Authorization: Bearer %s\r\nX-BotBod-Device-Id: %s\r\nX-BBP-Version: 1.0\r\n",
             access_tok, node_id_snap);

    esp_websocket_client_config_t wcfg = {
        .uri = ws_url,
        .headers = s_ws_headers,
        .crt_bundle_attach = esp_crt_bundle_attach,
        .task_prio = 6,
        .task_stack = BOTBOD_WS_CLIENT_TASK_STACK,
        .buffer_size = BOTBOD_WS_CLIENT_BUF_SIZE,
        .reconnect_timeout_ms = 5000,
        .network_timeout_ms = 10000,
    };
    esp_websocket_client_handle_t client = esp_websocket_client_init(&wcfg);
    if (!client) {
        return;
    }
    esp_websocket_register_events(client, WEBSOCKET_EVENT_ANY, ws_event_handler, NULL);

    bool installed = false;
    net_tx_lock();
    if (!s_ws && s_wifi_connected && is_provisioned_impl()) {
        s_ws = client;
        installed = true;
    }
    net_tx_unlock();

    if (installed) {
        esp_websocket_client_start(client);
        ESP_LOGI(TAG, "正在建立纯自主 BBP-Lite/1.0 长连接: %s (node=%s)", ws_url, node_id_snap);
    } else {
        esp_websocket_client_destroy(client);
    }
}

static void wifi_event_handler(void *arg, esp_event_base_t base,
                               int32_t event_id, void *event_data) {
    (void)arg;
    (void)event_data;
    if (base == WIFI_EVENT && event_id == WIFI_EVENT_STA_DISCONNECTED) {
        s_wifi_connected = false;
        xEventGroupClearBits(s_wifi_ev, WIFI_CONNECTED_BIT);
        esp_wifi_connect();
    } else if (base == IP_EVENT && event_id == IP_EVENT_STA_GOT_IP) {
        s_wifi_connected = true;
        xEventGroupSetBits(s_wifi_ev, WIFI_CONNECTED_BIT);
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

static void activate_and_connect_task(void *arg) {
    (void)arg;
    while (1) {
        botbod_softap_poll_auto_stop();
        uint32_t backoff_ms = 0;
        botbod_activate_result_t res = botbod_activate_step(&backoff_ms);
        if (res == BOTBOD_ACT_MINT_OK || is_provisioned_impl()) {
            maybe_refresh_expiring_tokens();
            ensure_ws_started();
        }
        TickType_t wait_ticks = backoff_ms > 0 ? pdMS_TO_TICKS(backoff_ms) : pdMS_TO_TICKS(3000);
        xSemaphoreTake(s_act_sem, wait_ticks);
    }
}

void botbod_net_clear_pairing_and_reconnect(void) {
    clear_pairing_impl();
    nvs_erase_key_impl("bb_sdk_tok");
    nvs_erase_key_impl(BOTBOD_NVS_DEVICE_ID);
    botbod_prov_reset_state();
    kick_activate_impl();
}

void botbod_net_request_restart(void) {
    request_restart_impl();
}

void botbod_net_kick_activate(void) {
    kick_activate_impl();
}

bool botbod_net_is_wifi_connected(void) {
    return s_wifi_connected;
}

bool botbod_net_is_ws_connected(void) {
    return atomic_load(&s_ws_connected);
}

bool botbod_net_is_voice_tx_busy(void) {
    return botbod_app_is_talking() || atomic_load_explicit(&s_vtx_busy, memory_order_acquire);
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
    if (!s_hub_cache_mutex) {
        s_hub_cache_mutex = xSemaphoreCreateMutexStatic(&s_hub_cache_mutex_buf);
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

    /* 自激活与令牌刷新任务直接执行 HTTPS TLS 1.3 握手与 NVS 落盘写 Flash，须位于内部 DRAM 且留足 10 KB 栈 */
    BaseType_t net_ok = xTaskCreate(activate_and_connect_task, "bb_net_bbp", 10240, NULL, 4, NULL);
    if (net_ok != pdPASS) {
        ESP_LOGE(TAG, "创建 bb_net_bbp 内部栈任务失败！");
    }
}
