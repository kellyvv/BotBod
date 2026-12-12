/*
 * Copyright (c) BotBod Contributors
 * ESP32-S3 原生局域网 mDNS 自动发现（lwip UDP 5353 多播）与免插线手机 SoftAP 配网门户
 * 严格使用 ESP-IDF 原生 esp_http_server / esp_wifi / lwip，零第三方私有组件依赖。
 * SPDX-License-Identifier: Apache-2.0
 */

#include "botbod_app_shared.h"
#include "botbod_core.h"
#include "botbod_i18n.h"

#include <errno.h>
#include <stdatomic.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "esp_http_server.h"
#include "esp_log.h"
#include "esp_netif.h"
#include "esp_timer.h"
#include "esp_wifi.h"
#include "freertos/FreeRTOS.h"
#include "freertos/semphr.h"
#include "lwip/inet.h"
#include "lwip/sockets.h"

static const char *TAG = "botbod.softap.mdns";

#define BOTBOD_MDNS_MCAST_ADDR "224.0.0.251"
#define BOTBOD_MDNS_MCAST_PORT 5353
#define BOTBOD_PORTAL_HTML_CAP 4608u

static StaticSemaphore_t s_softap_mutex_buf;
static SemaphoreHandle_t s_softap_mutex = NULL;
static esp_netif_t *s_ap_netif = NULL;
static httpd_handle_t s_portal_httpd = NULL;
static esp_timer_handle_t s_auto_stop_timer = NULL;
static atomic_bool s_softap_active = ATOMIC_VAR_INIT(false);
static atomic_bool s_pending_auto_stop = ATOMIC_VAR_INIT(false);
static char s_ap_ssid[33] = "BotBod-Setup-0000";

static void softap_lock(void) {
    if (!s_softap_mutex) {
        s_softap_mutex = xSemaphoreCreateMutexStatic(&s_softap_mutex_buf);
    }
    if (s_softap_mutex) {
        xSemaphoreTake(s_softap_mutex, portMAX_DELAY);
    }
}

static void softap_unlock(void) {
    if (s_softap_mutex) {
        xSemaphoreGive(s_softap_mutex);
    }
}

static void build_ap_ssid(char *out, size_t cap) {
    const char *nid = botbod_net_get_node_id();
    size_t len = nid ? strlen(nid) : 0u;
    const char *tail = (len >= 4u) ? (nid + len - 4u) : (len > 0u ? nid : "0000");
    snprintf(out, cap, "BotBod-Setup-%s", tail);
}

/* ==================== 1. 局域网 mDNS 中枢自动发现 ==================== */

bool botbod_softap_discover_hub_mdns(char *out_url, size_t cap) {
    if (!out_url || cap < 24u || !botbod_net_is_wifi_connected()) {
        return false;
    }

    int sock = socket(AF_INET, SOCK_DGRAM, IPPROTO_UDP);
    if (sock < 0) {
        return false;
    }

    int reuse = 1;
    setsockopt(sock, SOL_SOCKET, SO_REUSEADDR, &reuse, sizeof(reuse));

    struct timeval tv = {.tv_sec = 0, .tv_usec = 250000};
    setsockopt(sock, SOL_SOCKET, SO_RCVTIMEO, &tv, sizeof(tv));

    struct sockaddr_in bind_addr;
    memset(&bind_addr, 0, sizeof(bind_addr));
    bind_addr.sin_family = AF_INET;
    bind_addr.sin_port = htons(BOTBOD_MDNS_MCAST_PORT);
    bind_addr.sin_addr.s_addr = htonl(INADDR_ANY);
    if (bind(sock, (struct sockaddr *)&bind_addr, sizeof(bind_addr)) < 0) {
        /* 端口复用受限时退回随机本地端口发起单播/组播查询 */
        bind_addr.sin_port = 0;
        (void)bind(sock, (struct sockaddr *)&bind_addr, sizeof(bind_addr));
    }

    struct ip_mreq mreq;
    memset(&mreq, 0, sizeof(mreq));
    mreq.imr_multiaddr.s_addr = inet_addr(BOTBOD_MDNS_MCAST_ADDR);
    mreq.imr_interface.s_addr = htonl(INADDR_ANY);
    (void)setsockopt(sock, IPPROTO_IP, IP_ADD_MEMBERSHIP, &mreq, sizeof(mreq));

    struct sockaddr_in dst;
    memset(&dst, 0, sizeof(dst));
    dst.sin_family = AF_INET;
    dst.sin_port = htons(BOTBOD_MDNS_MCAST_PORT);
    dst.sin_addr.s_addr = inet_addr(BOTBOD_MDNS_MCAST_ADDR);

    uint8_t qbuf_svc[128];
    uint8_t qbuf_host[128];
    size_t qlen_svc = botbod_mdns_build_query("_botbod._tcp.local",
                                              BOTBOD_MDNS_TYPE_PTR,
                                              qbuf_svc, sizeof(qbuf_svc));
    if (qlen_svc > 0u) {
        (void)sendto(sock, qbuf_svc, qlen_svc, 0, (struct sockaddr *)&dst, sizeof(dst));
    }
    size_t qlen_host = botbod_mdns_build_query(BOTBOD_MDNS_DEFAULT_HOST,
                                               BOTBOD_MDNS_TYPE_A,
                                               qbuf_host, sizeof(qbuf_host));
    if (qlen_host > 0u) {
        (void)sendto(sock, qbuf_host, qlen_host, 0, (struct sockaddr *)&dst, sizeof(dst));
    }

    uint8_t rxbuf[768];
    botbod_mdns_result_t parsed;
    bool found = false;
    /* 基于单调时钟的 1.5 秒总窗口持续读取，过滤局域网其他设备 mDNS 噪音包，并在 600ms 处重发一次 */
    int64_t start_us = esp_timer_get_time();
    int64_t deadline_us = start_us + 1500000LL;
    bool resent = false;
    int max_packets = 64;
    while (esp_timer_get_time() < deadline_us && max_packets-- > 0) {
        int64_t now_us = esp_timer_get_time();
        if (!resent && (now_us - start_us) >= 600000LL) {
            resent = true;
            if (qlen_svc > 0u) {
                (void)sendto(sock, qbuf_svc, qlen_svc, 0, (struct sockaddr *)&dst, sizeof(dst));
            }
            if (qlen_host > 0u) {
                (void)sendto(sock, qbuf_host, qlen_host, 0, (struct sockaddr *)&dst, sizeof(dst));
            }
        }
        ssize_t n = recvfrom(sock, rxbuf, sizeof(rxbuf), 0, NULL, NULL);
        if (n <= 0) {
            continue;
        }
        if (botbod_mdns_parse_response(rxbuf, (size_t)n, &parsed) && parsed.found) {
            snprintf(out_url, cap, "%s", parsed.hub_url);
            ESP_LOGI(TAG, "mDNS 自动发现中枢成功: %s (host=%s)", out_url, parsed.hostname);
            found = true;
            break;
        }
    }

    close(sock);
    return found;
}

/* ==================== 2. 手机免插线 SoftAP 配网门户 ==================== */

/* 按 URL 查询参数 ?lang= > Accept-Language（含 q 权重与国际英文兜底）> 设备当前语言解析配网门户语言 */
static botbod_lang_t detect_portal_lang(httpd_req_t *req) {
    char qbuf[64] = "";
    char lval[16] = "";
    if (req && httpd_req_get_url_query_str(req, qbuf, sizeof(qbuf)) == ESP_OK &&
        httpd_query_key_value(qbuf, "lang", lval, sizeof(lval)) == ESP_OK) {
        botbod_lang_t parsed = BOTBOD_LANG_EN;
        if (botbod_i18n_parse_code(lval, &parsed)) {
            return parsed;
        }
    }
    char hdr[256] = "";
    if (req) {
        esp_err_t herr = httpd_req_get_hdr_value_str(req, "Accept-Language", hdr, sizeof(hdr));
        if ((herr == ESP_OK || herr == ESP_ERR_HTTPD_RESULT_TRUNC) && hdr[0] != '\0') {
            return botbod_i18n_match_accept_language(hdr, botbod_i18n_get_lang());
        }
    }
    return botbod_i18n_get_lang();
}

static esp_err_t send_portal_plain_err(httpd_req_t *req, const char *status, const char *msg) {
    httpd_resp_set_status(req, status);
    httpd_resp_set_type(req, "text/plain; charset=utf-8");
    httpd_resp_set_hdr(req, "Cache-Control", "no-store");
    return httpd_resp_send(req, msg ? msg : "Error", HTTPD_RESP_USE_STRLEN);
}

static esp_err_t portal_root_get_handler(httpd_req_t *req) {
    char *html = (char *)malloc(BOTBOD_PORTAL_HTML_CAP);
    if (!html) {
        httpd_resp_send_err(req, HTTPD_500_INTERNAL_SERVER_ERROR, "OOM");
        return ESP_FAIL;
    }
    char cur_hub[BOTBOD_HUB_URL_MAX] = "";
    botbod_net_get_hub_url(cur_hub, sizeof(cur_hub));
    botbod_lang_t lang = detect_portal_lang(req);
    size_t n = botbod_portal_render_html_lang(botbod_net_get_node_id(), s_ap_ssid,
                                              cur_hub, lang == BOTBOD_LANG_EN,
                                              html, BOTBOD_PORTAL_HTML_CAP);
    if (n == 0u) {
        free(html);
        httpd_resp_send_err(req, HTTPD_500_INTERNAL_SERVER_ERROR, "Render Overflow");
        return ESP_FAIL;
    }
    httpd_resp_set_type(req, "text/html; charset=utf-8");
    httpd_resp_set_hdr(req, "Cache-Control", "no-store");
    esp_err_t err = httpd_resp_send(req, html, (ssize_t)n);
    free(html);
    return err;
}

static esp_err_t portal_info_get_handler(httpd_req_t *req) {
    char json[320];
    int n = snprintf(json, sizeof(json),
                     "{\"node_id\":\"%s\",\"ap_ssid\":\"%s\",\"fw\":\"%s\","
                     "\"wifi_connected\":%s,\"provisioned\":%s}",
                     botbod_net_get_node_id(), s_ap_ssid, botbod_net_get_fw_version(),
                     botbod_net_is_wifi_connected() ? "true" : "false",
                     botbod_net_is_provisioned() ? "true" : "false");
    httpd_resp_set_type(req, "application/json; charset=utf-8");
    httpd_resp_set_hdr(req, "Cache-Control", "no-store");
    return httpd_resp_send(req, json, n > 0 ? n : HTTPD_RESP_USE_STRLEN);
}

static esp_err_t portal_captive_redirect_handler(httpd_req_t *req) {
    httpd_resp_set_status(req, "302 Found");
    httpd_resp_set_hdr(req, "Location", "http://192.168.4.1/");
    return httpd_resp_send(req, NULL, 0);
}

static esp_err_t portal_captive_404_handler(httpd_req_t *req, httpd_err_code_t err) {
    (void)err;
    return portal_captive_redirect_handler(req);
}

static esp_err_t portal_provision_post_handler(httpd_req_t *req) {
    botbod_lang_t lang = detect_portal_lang(req);
    bool is_en = (lang == BOTBOD_LANG_EN);

    if (req->content_len <= 0 || req->content_len > 2048) {
        send_portal_plain_err(req, "400 Bad Request",
                              is_en ? "Form payload is empty or too long" : "表单内容为空或超长");
        return ESP_OK;
    }
    char *body = (char *)calloc(1u, (size_t)req->content_len + 1u);
    if (!body) {
        send_portal_plain_err(req, "500 Internal Server Error",
                              is_en ? "Out of memory" : "内存不足");
        return ESP_FAIL;
    }

    size_t received = 0u;
    while (received < (size_t)req->content_len) {
        int r = httpd_req_recv(req, body + received, (size_t)req->content_len - received);
        if (r <= 0) {
            if (r == HTTPD_SOCK_ERR_TIMEOUT) {
                continue;
            }
            memset(body, 0, (size_t)req->content_len + 1u);
            free(body);
            return ESP_FAIL;
        }
        received += (size_t)r;
    }
    body[received] = '\0';

    botbod_portal_form_t form;
    char err_msg[128] = "";
    bool ok = botbod_portal_parse_urlencoded_lang(body, received, is_en, &form,
                                                  err_msg, sizeof(err_msg));
    memset(body, 0, (size_t)req->content_len + 1u);
    free(body);

    if (!ok) {
        send_portal_plain_err(req, "400 Bad Request", err_msg);
        return ESP_OK;
    }

    ok = botbod_portal_apply_form_lang(&form, is_en, err_msg, sizeof(err_msg));
    botbod_portal_wipe_form(&form);

    if (!ok) {
        send_portal_plain_err(req, "500 Internal Server Error", err_msg);
        return ESP_OK;
    }

    char ok_html[768];
    int n = snprintf(
        ok_html, sizeof(ok_html),
        "<!doctype html><html lang=\"%s\"><head><meta charset=\"utf-8\">"
        "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
        "<title>%s</title></head><body style=\"font-family:system-ui;"
        "background:#0f172a;color:#f8fafc;padding:24px\"><h2>%s</h2>"
        "<p>%s</p></body></html>",
        botbod_i18n_get_bcp47(lang),
        bb_tr_lang(BB_STR_PORTAL_SAVED_TITLE, lang),
        bb_tr_lang(BB_STR_PORTAL_SAVED_TITLE, lang),
        bb_tr_lang(BB_STR_PORTAL_SAVED_BODY, lang));
    httpd_resp_set_type(req, "text/html; charset=utf-8");
    return httpd_resp_send(req, ok_html, n > 0 ? n : HTTPD_RESP_USE_STRLEN);
}

static void auto_stop_softap_cb(void *arg) {
    (void)arg;
    /* 严禁在 3584 B 的 ESP_TIMER_TASK 回调中直接调用 httpd_stop / esp_wifi_set_mode，
     * 仅投递原子关停标记并唤醒 6144 B 内部栈的 bb_net_bbp 任务执行受控关停 */
    if (botbod_net_is_wifi_connected()) {
        atomic_store(&s_pending_auto_stop, true);
        botbod_net_kick_activate();
    }
}

void botbod_softap_poll_auto_stop(void) {
    if (atomic_exchange(&s_pending_auto_stop, false)) {
        if (botbod_net_is_wifi_connected()) {
            botbod_softap_portal_stop();
        }
    }
}

void botbod_softap_notify_wifi_got_ip(void) {
    if (!atomic_load(&s_softap_active)) {
        return;
    }
    softap_lock();
    if (!atomic_load(&s_softap_active)) {
        softap_unlock();
        return;
    }
    if (!s_auto_stop_timer) {
        const esp_timer_create_args_t targs = {
            .callback = auto_stop_softap_cb,
            .arg = NULL,
            .dispatch_method = ESP_TIMER_TASK,
            .name = "bb_ap_stop",
        };
        if (esp_timer_create(&targs, &s_auto_stop_timer) != ESP_OK) {
            s_auto_stop_timer = NULL;
        }
    }
    if (s_auto_stop_timer) {
        esp_timer_stop(s_auto_stop_timer);
        /* 连上家庭 Wi-Fi 后延迟 15 秒自动关闭 SoftAP，给手机端留出回执渲染窗口 */
        esp_timer_start_once(s_auto_stop_timer, 15000000ULL);
    }
    softap_unlock();
}

bool botbod_softap_portal_start(void) {
    softap_lock();
    if (atomic_load(&s_softap_active)) {
        softap_unlock();
        return true;
    }
    atomic_store(&s_pending_auto_stop, false);
    if (s_auto_stop_timer) {
        esp_timer_stop(s_auto_stop_timer);
    }
    if (!s_ap_netif) {
        s_ap_netif = esp_netif_create_default_wifi_ap();
    }
    build_ap_ssid(s_ap_ssid, sizeof(s_ap_ssid));

    wifi_config_t ap_cfg;
    memset(&ap_cfg, 0, sizeof(ap_cfg));
    size_t ap_ssid_len = strlen(s_ap_ssid);
    if (ap_ssid_len >= sizeof(ap_cfg.ap.ssid)) {
        ap_ssid_len = sizeof(ap_cfg.ap.ssid) - 1u;
    }
    memcpy(ap_cfg.ap.ssid, s_ap_ssid, ap_ssid_len);
    ap_cfg.ap.ssid[ap_ssid_len] = '\0';
    ap_cfg.ap.ssid_len = (uint8_t)ap_ssid_len;
    ap_cfg.ap.channel = 1;
    ap_cfg.ap.max_connection = 2;
    ap_cfg.ap.authmode = WIFI_AUTH_OPEN;

    if (esp_wifi_set_mode(WIFI_MODE_APSTA) != ESP_OK ||
        esp_wifi_set_config(WIFI_IF_AP, &ap_cfg) != ESP_OK) {
        ESP_LOGE(TAG, "启动免插线配网 SoftAP 失败");
        softap_unlock();
        return false;
    }

    httpd_config_t hcfg = HTTPD_DEFAULT_CONFIG();
    hcfg.server_port = 80;
    hcfg.max_uri_handlers = 8;
    hcfg.max_open_sockets = 4;
    hcfg.lru_purge_enable = true;
    /* HTTP 服务处理 POST /api/provision 需执行表单解码、NVS 写 Flash 与 Wi-Fi 重配，保留 6144 B 内部 DRAM 栈 */
    hcfg.stack_size = 6144;
    if (httpd_start(&s_portal_httpd, &hcfg) != ESP_OK) {
        ESP_LOGE(TAG, "启动手机配网 HTTP 门户失败，已回滚关闭热点");
        (void)esp_wifi_set_mode(WIFI_MODE_STA);
        softap_unlock();
        return false;
    }

    static const httpd_uri_t k_uris[] = {
        {.uri = "/", .method = HTTP_GET, .handler = portal_root_get_handler},
        {.uri = "/api/info", .method = HTTP_GET, .handler = portal_info_get_handler},
        {.uri = "/api/provision", .method = HTTP_POST, .handler = portal_provision_post_handler},
        {.uri = "/generate_204", .method = HTTP_GET, .handler = portal_captive_redirect_handler},
        {.uri = "/hotspot-detect.html", .method = HTTP_GET, .handler = portal_captive_redirect_handler},
        {.uri = "/connecttest.txt", .method = HTTP_GET, .handler = portal_captive_redirect_handler},
    };
    for (size_t i = 0u; i < sizeof(k_uris) / sizeof(k_uris[0]); ++i) {
        httpd_register_uri_handler(s_portal_httpd, &k_uris[i]);
    }
    httpd_register_err_handler(s_portal_httpd, HTTPD_404_NOT_FOUND, portal_captive_404_handler);

    atomic_store(&s_softap_active, true);
    ESP_LOGI(TAG, "已开启手机免插线配网热点 %s（访问 http://192.168.4.1）", s_ap_ssid);
    softap_unlock();
    return true;
}

void botbod_softap_portal_stop(void) {
    softap_lock();
    atomic_store(&s_pending_auto_stop, false);
    if (s_auto_stop_timer) {
        esp_timer_stop(s_auto_stop_timer);
    }
    if (s_portal_httpd) {
        httpd_stop(s_portal_httpd);
        s_portal_httpd = NULL;
    }
    if (atomic_load(&s_softap_active)) {
        esp_wifi_set_mode(WIFI_MODE_STA);
        atomic_store(&s_softap_active, false);
        ESP_LOGI(TAG, "已关闭手机免插线配网热点，恢复纯 STA 模式");
    }
    softap_unlock();
}

bool botbod_softap_portal_is_active(void) {
    return atomic_load(&s_softap_active);
}

const char *botbod_softap_get_ssid(void) {
    return s_ap_ssid;
}
