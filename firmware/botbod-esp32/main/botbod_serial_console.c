/*
 * Copyright (c) BotBod Contributors
 * 纯自主 USB-Serial-JTAG 串口控制台（原子行写、超长行报错与全协议调参配网）
 * SPDX-License-Identifier: Apache-2.0
 */

#include "botbod_app_shared.h"
#include "botbod_core.h"
#include "botbod_disp.h"

#include <stdio.h>
#include <string.h>

#include "driver/usb_serial_jtag.h"
#include "esp_log.h"
#include "freertos/FreeRTOS.h"
#include "freertos/semphr.h"
#include "freertos/task.h"

static const char *TAG = "botbod.console";
static bool s_console_started = false;
static StaticSemaphore_t s_tx_mutex_buf;
static SemaphoreHandle_t s_tx_mutex = NULL;

static void console_write_line(const char *line) {
    if (!line || !line[0]) {
        return;
    }
    if (!s_tx_mutex) {
        s_tx_mutex = xSemaphoreCreateMutexStatic(&s_tx_mutex_buf);
    }
    if (s_tx_mutex) {
        xSemaphoreTake(s_tx_mutex, portMAX_DELAY);
    }
    size_t len = strlen(line);
    if (len > BOTBOD_SERIAL_REPLY_MAX) {
        len = BOTBOD_SERIAL_REPLY_MAX;
    }
    if (len > 0u) {
        usb_serial_jtag_write_bytes((const uint8_t *)line, len, pdMS_TO_TICKS(150));
    }
    static const uint8_t k_crlf[2] = {'\r', '\n'};
    usb_serial_jtag_write_bytes(k_crlf, sizeof(k_crlf), pdMS_TO_TICKS(50));
    if (s_tx_mutex) {
        xSemaphoreGive(s_tx_mutex);
    }
}

static void console_task(void *arg) {
    (void)arg;
    static char line_buf[512];
    static char reply_buf[BOTBOD_SERIAL_REPLY_MAX];
    size_t pos = 0;
    bool overflow = false;
    uint8_t ch = 0;

    while (1) {
        int n = usb_serial_jtag_read_bytes(&ch, 1, pdMS_TO_TICKS(50));
        if (n <= 0) {
            continue;
        }
        if (ch == '\r' || ch == '\n') {
            if (pos > 0) {
                line_buf[pos] = '\0';
                bool handled = false;
                if (overflow) {
                    handled = botbod_serial_handle_oversize_line(line_buf, reply_buf, sizeof(reply_buf));
                } else {
                    handled = botbod_serial_handle_line(line_buf, reply_buf, sizeof(reply_buf));
                    if (!handled) {
                        handled = botbod_disp_handle_serial_cmd(line_buf, reply_buf, sizeof(reply_buf));
                    }
                    if (!handled) {
                        handled = botbod_imu_handle_serial_cmd(line_buf, reply_buf, sizeof(reply_buf));
                    }
                    if (!handled) {
                        handled = botbod_avatar_handle_serial_cmd(line_buf, reply_buf, sizeof(reply_buf));
                    }
                    if (!handled) {
                        handled = botbod_wardrobe_handle_serial_cmd(line_buf, reply_buf, sizeof(reply_buf));
                    }
                    if (!handled) {
                        handled = botbod_net_handle_voice_serial_cmd(line_buf, reply_buf, sizeof(reply_buf));
                    }
                    if (!handled && strcmp(line_buf, ">talk_start") == 0) {
                        botbod_app_poke_activity();
                        botbod_app_set_talking_from_ui(true);
                        snprintf(reply_buf, sizeof(reply_buf), "@talk_start ok");
                        handled = true;
                    } else if (!handled && strcmp(line_buf, ">talk_stop") == 0) {
                        botbod_app_poke_activity();
                        botbod_app_set_talking_from_ui(false);
                        snprintf(reply_buf, sizeof(reply_buf), "@talk_stop ok");
                        handled = true;
                    }
                }
                if (handled && reply_buf[0] != '\0') {
                    console_write_line(reply_buf);
                }
                memset(line_buf, 0, sizeof(line_buf));
                pos = 0;
                overflow = false;
            }
            continue;
        }
        if (pos + 1u < sizeof(line_buf)) {
            line_buf[pos++] = (char)ch;
        } else {
            overflow = true;
        }
    }
}

void botbod_serial_console_start(void) {
    if (s_console_started) {
        return;
    }
    if (!s_tx_mutex) {
        s_tx_mutex = xSemaphoreCreateMutexStatic(&s_tx_mutex_buf);
    }
    usb_serial_jtag_driver_config_t cfg = USB_SERIAL_JTAG_DRIVER_CONFIG_DEFAULT();
    cfg.rx_buffer_size = 1024;
    cfg.tx_buffer_size = 1024;
    esp_err_t err = usb_serial_jtag_driver_install(&cfg);
    if (err != ESP_OK && err != ESP_ERR_INVALID_STATE) {
        ESP_LOGW(TAG, "USB-Serial-JTAG 驱动安装返回: %s", esp_err_to_name(err));
    }
    s_console_started = true;
    /* 串口控制台直接读写 NVS（写 Flash 会临时关闭外部 Cache），任务栈必须位于内部 DRAM */
    if (xTaskCreate(console_task, "bb_console", 4096, NULL, 4, NULL) != pdPASS) {
        ESP_LOGE(TAG, "创建 bb_console 内部栈任务失败！");
    }
    ESP_LOGI(TAG, "串口四合一配网与调参控制台已就绪");
}
