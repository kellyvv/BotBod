/*
 * Copyright (c) BotBod Contributors
 * 纯自主 Wi-Fi 配网、/device_token/mint 与 /refresh 令牌生命周期管理、BBP-Lite/1.0 客户端
 * 复用本仓零堆分配 libbbp_lite 协议核（零外部私有 SDK 依赖）
 * SPDX-License-Identifier: Apache-2.0
 */

#include "board_hal.h"
#include "botbod_app_shared.h"
#include "botbod_core.h"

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

#define WIFI_CONNECTED_BIT         BIT0
#define BOTBOD_WS_CLIENT_BUF_SIZE  8192
#define BOTBOD_WS_CLIENT_TASK_STACK 6144
#define BOTBOD_WS_REASM_CAP        32768u

static EventGroupHandle_t s_wifi_ev = NULL;
static SemaphoreHandle_t s_act_sem = NULL;
static StaticSemaphore_t s_net_tx_mutex_buf;
static SemaphoreHandle_t s_net_tx_mutex = NULL;
static StaticSemaphore_t s_hub_cache_mutex_buf;
static SemaphoreHandle_t s_hub_cache_mutex = NULL;
static char s_cached_hub_url[BOTBOD_HUB_URL_MAX] = "";

static bool s_wifi_connected = false;
static bool s_ws_connected = false;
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
static uint8_t *s_audio_frame_buf = NULL;
static uint8_t *s_ws_reasm_buf = NULL;
static botbod_ws_reasm_t s_ws_reasm;
/* 供单线程 ws_event_handler 复用的 PSRAM 临时槽位，避免在 WebSocket 任务栈分配 >2 KB 对象 */
static botbod_ui_approval_item_t *s_ws_approval_tmp = NULL;
static botbod_ui_bot_entry_t *s_ws_bots_tmp = NULL;
static uint32_t s_turn_counter = 0;
static uint32_t s_audio_seq = 0;
static char s_active_turn_id[48] = "";
static char s_stream_sub_turn_id[64] = "";
static char s_stream_sub_buf[256] = "";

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

static void stop_ws_locked(void) {
    if (s_ws) {
        esp_websocket_client_stop(s_ws);
        esp_websocket_client_destroy(s_ws);
        s_ws = NULL;
    }
    s_ws_connected = false;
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
    net_tx_lock();
    stop_ws_locked();
    net_tx_unlock();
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
    esp_wifi_disconnect();
    esp_wifi_set_config(WIFI_IF_STA, &wcfg);
    esp_wifi_connect();
    ESP_LOGI(TAG, "开始连接 Wi-Fi: %s", ssid);
}

static bool wifi_is_connected_impl(void) {
    return s_wifi_connected;
}

static bool ws_is_connected_impl(void) {
    return s_ws_connected;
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
    stop_ws_locked();
    net_tx_unlock();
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
        net_tx_lock();
        stop_ws_locked();
        net_tx_unlock();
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

static void send_envelope_locked(const bbp_envelope_t *env) {
    if (!s_ws || !s_ws_connected || !s_json_scratch) {
        return;
    }
    size_t out_len = 0;
    if (bbp_envelope_encode(env, s_json_scratch, 8192u, &out_len) == BBP_OK) {
        esp_websocket_client_send_text(s_ws, s_json_scratch, (int)out_len, pdMS_TO_TICKS(1000));
    }
}

static void send_device_manifest(void) {
    net_tx_lock();
    if (!s_tx_env || !s_bbp_ctx) {
        net_tx_unlock();
        return;
    }
    char active_bot_id[BOTBOD_BOT_ID_MAX + 1] = "";
    /* 仅当设备侧明确持久化过用户选定 Bot 时才随清单上报，避免冷启/重连以默认值覆盖中枢路由 */
    bool has_persisted_bot =
        botbod_net_nvs_get_str("bb_active_bot", active_bot_id, sizeof(active_bot_id)) &&
        active_bot_id[0] != '\0';

    uint64_t seq = 0;
    bbp_client_alloc_seq(s_bbp_ctx, &seq);
    bbp_envelope_init(s_tx_env, BBP_MSG_DEVICE_MANIFEST);
    snprintf(s_tx_env->id, sizeof(s_tx_env->id), "mf-%llu", (unsigned long long)seq);
    s_tx_env->ts = now_ms();
    s_tx_env->seq = seq;

    bbp_device_manifest_t *m = &s_tx_env->payload.device_manifest;
    net_copy_cstr(m->node_id, sizeof(m->node_id), s_node_id);
    net_copy_cstr(m->model_id, sizeof(m->model_id), botbod_board_info()->board_id);
    net_copy_cstr(m->display_name, sizeof(m->display_name), "BotBod 微雪 1.75C 圆屏终端");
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
                  "BotBod 纯自主 ESP32-S3 微雪 1.75C 原生终端（BBP-Lite/1.0）");

    send_envelope_locked(s_tx_env);
    net_tx_unlock();
    ESP_LOGI(TAG, "已发送 BBP-Lite/1.0 device.manifest (node=%s, bot=%s)",
             s_node_id, active_bot_id);
}

/* 向中枢发送 BBP-Lite/1.0 扩展原语 bot.list 请求，实时同步用户真实启用的智能体清单 */
static void send_bot_list_request(void) {
    net_tx_lock();
    if (!s_ws || !s_ws_connected || !s_bbp_ctx || !s_json_scratch) {
        net_tx_unlock();
        return;
    }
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
        esp_websocket_client_send_text(s_ws, s_json_scratch, n, pdMS_TO_TICKS(1000));
    }
    net_tx_unlock();
}

static void send_wardrobe_catalog_request(void) {
    net_tx_lock();
    if (!s_ws || !s_ws_connected || !s_bbp_ctx || !s_json_scratch) {
        net_tx_unlock();
        return;
    }
    uint64_t seq = 0;
    bbp_client_alloc_seq(s_bbp_ctx, &seq);
    int n = snprintf(
        s_json_scratch, 8192u,
        "{\"version\":\"1.0\",\"type\":\"wardrobe.event\",\"id\":\"wc-%llu\","
        "\"ts\":%llu,\"seq\":%llu,\"payload\":{\"action\":\"catalog_req\",\"outfit_id\":\"%s\"}}",
        (unsigned long long)seq,
        (unsigned long long)now_ms(),
        (unsigned long long)seq,
        botbod_wardrobe_get_outfit_id());
    if (n > 0 && (size_t)n < 8192u) {
        esp_websocket_client_send_text(s_ws, s_json_scratch, n, pdMS_TO_TICKS(1000));
    }
    net_tx_unlock();
}

void botbod_net_notify_outfit_install_done(const char *outfit_id, bool ok,
                                           const char *current_outfit_id,
                                           const char *pack_id, uint32_t elapsed_ms,
                                           const char *err_msg) {
    net_tx_lock();
    if (!s_ws || !s_ws_connected || !s_bbp_ctx || !s_json_scratch) {
        net_tx_unlock();
        return;
    }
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
            if (err_msg && err_msg[0]) {
                cJSON_AddStringToObject(pl, "error", err_msg);
            }
        }
        if (cJSON_PrintPreallocated(root, s_json_scratch, 8192, false)) {
            esp_websocket_client_send_text(s_ws, s_json_scratch,
                                           (int)strlen(s_json_scratch), pdMS_TO_TICKS(1000));
        }
        cJSON_Delete(root);
    }
    net_tx_unlock();
}

void botbod_net_request_outfit_select(const char *outfit_id) {
    if (!outfit_id || !outfit_id[0]) return;
    net_tx_lock();
    if (!s_ws || !s_ws_connected || !s_bbp_ctx || !s_json_scratch) {
        net_tx_unlock();
        return;
    }
    uint64_t seq = 0;
    bbp_client_alloc_seq(s_bbp_ctx, &seq);
    int n = snprintf(
        s_json_scratch, 8192u,
        "{\"version\":\"1.0\",\"type\":\"wardrobe.event\",\"id\":\"ws-%llu\","
        "\"ts\":%llu,\"seq\":%llu,\"payload\":{\"action\":\"select_outfit\",\"outfit_id\":\"%s\"}}",
        (unsigned long long)seq,
        (unsigned long long)now_ms(),
        (unsigned long long)seq,
        outfit_id);
    if (n > 0 && (size_t)n < 8192u) {
        esp_websocket_client_send_text(s_ws, s_json_scratch, n, pdMS_TO_TICKS(1000));
    }
    net_tx_unlock();
}

void botbod_net_request_wardrobe_auto(bool enabled) {
    net_tx_lock();
    if (!s_ws || !s_ws_connected || !s_bbp_ctx || !s_json_scratch) {
        net_tx_unlock();
        return;
    }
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
        esp_websocket_client_send_text(s_ws, s_json_scratch, n, pdMS_TO_TICKS(1000));
    }
    net_tx_unlock();
}

void botbod_net_request_wardrobe_effect(const char *effect_slug) {
    if (!effect_slug || !effect_slug[0]) return;
    net_tx_lock();
    if (!s_ws || !s_ws_connected || !s_bbp_ctx || !s_json_scratch) {
        net_tx_unlock();
        return;
    }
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
        esp_websocket_client_send_text(s_ws, s_json_scratch, n, pdMS_TO_TICKS(1000));
    }
    net_tx_unlock();
}

static void send_approval_decision_enum(const botbod_ui_approval_item_t *item,
                                        bbp_approval_decision_t decision,
                                        int option_idx,
                                        bool timed_out,
                                        bool from_touch) {
    if (!item) {
        return;
    }
    net_tx_lock();
    if (!s_tx_env || !s_bbp_ctx || !s_ws || !s_ws_connected || !s_json_scratch) {
        net_tx_unlock();
        return;
    }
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
        bool sent_enriched = false;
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
                        size_t new_len = strlen(s_json_scratch);
                        esp_websocket_client_send_text(s_ws, s_json_scratch, (int)new_len,
                                                       pdMS_TO_TICKS(1000));
                        sent_enriched = true;
                    }
                }
                cJSON_Delete(root);
            }
        }
        if (!sent_enriched) {
            esp_websocket_client_send_text(s_ws, s_json_scratch, (int)out_len, pdMS_TO_TICKS(1000));
        }
    }
    net_tx_unlock();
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
    net_tx_lock();
    if (!s_tx_env || !s_bbp_ctx) {
        net_tx_unlock();
        return;
    }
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
    send_envelope_locked(s_tx_env);
    net_tx_unlock();
}

static void begin_voice_turn_locked(void) {
    if (!s_tx_env || !s_bbp_ctx || !s_ws_connected) {
        return;
    }
    s_turn_counter++;
    s_audio_seq = 0;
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
    send_envelope_locked(s_tx_env);
}

void botbod_net_begin_voice_turn(void) {
    net_tx_lock();
    begin_voice_turn_locked();
    net_tx_unlock();
}

static void push_voice_frame_locked(const int16_t *pcm, size_t samples, bool eos) {
    if (!s_ws || !s_ws_connected || !s_audio_frame_buf) {
        return;
    }
    if (!eos && (!pcm || samples == 0)) {
        return;
    }
    size_t payload_bytes = (pcm && samples > 0) ? samples * sizeof(int16_t) : 0u;
    if (payload_bytes > 4096u) {
        payload_bytes = 4096u;
    }
    /* 修复 C11 未定义行为：先自增获取唯一帧序号再计算时间戳 */
    uint32_t seq_now = s_audio_seq++;
    bbp_audio_header_t hdr = {
        .version = BBP_AUDIO_VERSION_1,
        .end_of_stream = eos,
        .offline_replay = false,
        .codec = BBP_CODEC_PCM16LE,
        .sample_rate_hz = 16000u,
        .channels = 1u,
        .frame_ms = 20u,
        .payload_len = (uint16_t)payload_bytes,
        .seq = seq_now,
        .timestamp_ms = seq_now * 20u,
    };
    size_t frame_len = 0;
    if (bbp_audio_frame_pack(&hdr, (const uint8_t *)pcm,
                             s_audio_frame_buf, 4096u + BBP_AUDIO_HEADER_SIZE,
                             &frame_len) == BBP_OK) {
        esp_websocket_client_send_bin(s_ws, (const char *)s_audio_frame_buf,
                                      (int)frame_len, pdMS_TO_TICKS(500));
    }
}

void botbod_net_push_voice_pcm(const int16_t *pcm, size_t samples, bool eos) {
    net_tx_lock();
    /* 若持续监听期间网络刚重连恢复，自动补发 turn.start 无缝续传 */
    if (!eos && s_ws_connected && s_active_turn_id[0] == '\0') {
        begin_voice_turn_locked();
    }
    push_voice_frame_locked(pcm, samples, eos);
    net_tx_unlock();
}

void botbod_net_end_voice_turn(void) {
    net_tx_lock();
    if (!s_tx_env || !s_bbp_ctx || !s_ws_connected || s_active_turn_id[0] == '\0') {
        net_tx_unlock();
        return;
    }
    /* 先发送流尾 eos=true 标记帧，再发送 turn.end 闭合语音回合 */
    push_voice_frame_locked(NULL, 0u, true);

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
    send_envelope_locked(s_tx_env);
    s_active_turn_id[0] = '\0';
    net_tx_unlock();
}

static void send_device_result_locked(const char *invoke_id, bool ok,
                                      const char *payload_json,
                                      const char *err_code, const char *err_msg) {
    if (!invoke_id || !s_tx_env || !s_bbp_ctx) {
        return;
    }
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
    send_envelope_locked(s_tx_env);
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
            if (cJSON_IsString(j_av) && j_av->valuestring) {
                if (!botbod_app_apply_setting_avatar(j_av->valuestring)) {
                    settings_ok = false;
                    err_code = "AVATAR_PACK_UNAVAILABLE";
                    err_msg = "目标形象外观包不可用或未就绪";
                }
            }
            if (cJSON_IsString(j_lang) && j_lang->valuestring) {
                if (!botbod_app_apply_setting_lang(j_lang->valuestring)) {
                    settings_ok = false;
                    err_code = "INVALID_LANGUAGE";
                    err_msg = "不支持的界面语言参数";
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
    net_tx_lock();
    send_device_result_locked(inv->invoke_id, ok, res_json, err_code, err_msg);
    net_tx_unlock();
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

static void handle_ws_text_frame(const char *data, int len) {
    if (!s_rx_env || !data || len <= 0) {
        return;
    }
    if (bbp_envelope_decode(data, (size_t)len, s_rx_env) != BBP_OK) {
        try_handle_bot_list_frame(data, len);
        return;
    }
    bbp_client_apply_inbound(s_bbp_ctx, s_rx_env);

    switch (s_rx_env->type) {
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
        if (strcmp(s_stream_sub_turn_id, tid) != 0) {
            net_copy_cstr(s_stream_sub_turn_id, sizeof(s_stream_sub_turn_id), tid);
            s_stream_sub_buf[0] = '\0';
        }
        if (delta && delta[0] != '\0') {
            size_t cur_len = strlen(s_stream_sub_buf);
            size_t add_len = strlen(delta);
            const size_t max_len = sizeof(s_stream_sub_buf) - 1u;
            if (add_len >= max_len) {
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
        botbod_app_set_mood(0u);
        s_stream_sub_turn_id[0] = '\0';
        s_stream_sub_buf[0] = '\0';
        if (s_rx_env->payload.turn_done.has_final_text &&
            s_rx_env->payload.turn_done.final_text[0] != '\0') {
            botbod_app_show_subtitle(s_rx_env->payload.turn_done.final_text);
            botbod_ui_menu_record_chat(false, s_rx_env->payload.turn_done.final_text);
        }
        break;
    case BBP_MSG_UI_CARD:
        botbod_app_poke_activity();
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
        ahdr.codec == BBP_CODEC_PCM16LE && ahdr.payload_len > 0) {
        /* 夜间免打扰模式静默屏蔽非紧急播报，但不影响物理审批弹窗 */
        if (!botbod_app_get_dnd() || botbod_app_get_mood() == 4u) {
            botbod_app_set_mood(3u);
            botbod_board_audio_write_rate((const int16_t *)payload,
                                          ahdr.payload_len / 2u,
                                          ahdr.sample_rate_hz);
        }
        if (ahdr.end_of_stream && botbod_app_get_mood() == 3u) {
            botbod_app_set_mood(0u);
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
        s_ws_connected = true;
        atomic_store(&s_ws_consec_errors, 0);
        botbod_ws_reasm_reset(&s_ws_reasm);
        if (s_bbp_ctx) {
            bbp_client_set_online(s_bbp_ctx, true);
        }
        send_device_manifest();
        send_bot_list_request();
        send_wardrobe_catalog_request();
        break;
    case WEBSOCKET_EVENT_ERROR: {
        s_ws_connected = false;
        net_tx_lock();
        s_active_turn_id[0] = '\0';
        net_tx_unlock();
        botbod_ws_reasm_reset(&s_ws_reasm);
        int http_code = ev ? ev->error_handle.esp_ws_handshake_status_code : 0;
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
        s_ws_connected = false;
        net_tx_lock();
        s_active_turn_id[0] = '\0';
        net_tx_unlock();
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
    net_tx_lock();
    if (s_ws || !s_wifi_connected || !is_provisioned_impl()) {
        net_tx_unlock();
        return;
    }
    char hub_url[BOTBOD_HUB_URL_MAX] = "";
    char access_tok[256] = "";
    char ws_url[320] = "";
    if (!botbod_net_nvs_get_str(BOTBOD_NVS_HUB_URL, hub_url, sizeof(hub_url)) ||
        !botbod_net_nvs_get_str(BOTBOD_NVS_ACCESS_TOK, access_tok, sizeof(access_tok)) ||
        !botbod_build_bbp_ws_url(hub_url, ws_url, sizeof(ws_url))) {
        net_tx_unlock();
        return;
    }

    static char s_ws_headers[512];
    snprintf(s_ws_headers, sizeof(s_ws_headers),
             "Authorization: Bearer %s\r\nX-BotBod-Device-Id: %s\r\nX-BBP-Version: 1.0\r\n",
             access_tok, s_node_id);

    esp_websocket_client_config_t wcfg = {
        .uri = ws_url,
        .headers = s_ws_headers,
        .crt_bundle_attach = esp_crt_bundle_attach,
        .task_stack = BOTBOD_WS_CLIENT_TASK_STACK,
        .buffer_size = BOTBOD_WS_CLIENT_BUF_SIZE,
        .reconnect_timeout_ms = 5000,
        .network_timeout_ms = 10000,
    };
    s_ws = esp_websocket_client_init(&wcfg);
    if (s_ws) {
        esp_websocket_register_events(s_ws, WEBSOCKET_EVENT_ANY, ws_event_handler, NULL);
        esp_websocket_client_start(s_ws);
        ESP_LOGI(TAG, "正在建立纯自主 BBP-Lite/1.0 长连接: %s (node=%s)", ws_url, s_node_id);
    }
    net_tx_unlock();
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
    return s_ws_connected;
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
    s_audio_frame_buf = heap_caps_calloc(1, 4096u + BBP_AUDIO_HEADER_SIZE,
                                         MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    s_ws_reasm_buf = heap_caps_calloc(1, BOTBOD_WS_REASM_CAP,
                                      MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    s_ws_approval_tmp = heap_caps_calloc(1, sizeof(botbod_ui_approval_item_t),
                                         MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    s_ws_bots_tmp = heap_caps_calloc(BOTBOD_MAX_BOTS, sizeof(botbod_ui_bot_entry_t),
                                     MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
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

    char saved_ssid[BOTBOD_SSID_MAX + 1] = "";
    char saved_pass[BOTBOD_PASS_MAX + 1] = "";
    if (botbod_net_nvs_get_str(BOTBOD_NVS_WIFI_SSID, saved_ssid, sizeof(saved_ssid)) && saved_ssid[0]) {
        botbod_net_nvs_get_str(BOTBOD_NVS_WIFI_PASS, saved_pass, sizeof(saved_pass));
        apply_wifi_impl(saved_ssid, saved_pass);
    } else {
        /* 首次开机尚未配置家庭 Wi-Fi 时自动开启免插线手机配网热点 */
        botbod_softap_portal_start();
    }

    /* 自激活与令牌刷新任务直接执行 NVS 落盘写 Flash，任务栈必须位于内部 DRAM */
    BaseType_t net_ok = xTaskCreate(activate_and_connect_task, "bb_net_bbp", 6144, NULL, 4, NULL);
    if (net_ok != pdPASS) {
        ESP_LOGE(TAG, "创建 bb_net_bbp 内部栈任务失败！");
    }
}
