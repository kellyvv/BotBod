/*
 * Copyright (c) BotBod Contributors
 * 主机侧界面预览器用的 esp_err.h 最小桩：只提供错误码类型、常用错误码与检查宏
 * SPDX-License-Identifier: Apache-2.0
 */

#pragma once

#include <stdio.h>
#include <stdlib.h>

#ifdef __cplusplus
extern "C" {
#endif

typedef int esp_err_t;

/* 与 ESP-IDF 取值一致的常用错误码 */
#define ESP_OK                    0
#define ESP_FAIL                  (-1)
#define ESP_ERR_NO_MEM            0x101
#define ESP_ERR_INVALID_ARG       0x102
#define ESP_ERR_INVALID_STATE     0x103
#define ESP_ERR_INVALID_SIZE      0x104
#define ESP_ERR_NOT_FOUND         0x105
#define ESP_ERR_NOT_SUPPORTED     0x106
#define ESP_ERR_TIMEOUT           0x107
#define ESP_ERR_INVALID_RESPONSE  0x108
#define ESP_ERR_INVALID_CRC       0x109
#define ESP_ERR_INVALID_VERSION   0x10A
#define ESP_ERR_INVALID_MAC       0x10B
#define ESP_ERR_NOT_FINISHED      0x10C
#define ESP_ERR_NOT_ALLOWED       0x10D

/* 把错误码转成可读名称；未收录的错误码统一返回 "ESP_ERR_UNKNOWN" */
static inline const char *esp_err_to_name(esp_err_t code) {
    switch (code) {
    case ESP_OK: return "ESP_OK";
    case ESP_FAIL: return "ESP_FAIL";
    case ESP_ERR_NO_MEM: return "ESP_ERR_NO_MEM";
    case ESP_ERR_INVALID_ARG: return "ESP_ERR_INVALID_ARG";
    case ESP_ERR_INVALID_STATE: return "ESP_ERR_INVALID_STATE";
    case ESP_ERR_INVALID_SIZE: return "ESP_ERR_INVALID_SIZE";
    case ESP_ERR_NOT_FOUND: return "ESP_ERR_NOT_FOUND";
    case ESP_ERR_NOT_SUPPORTED: return "ESP_ERR_NOT_SUPPORTED";
    case ESP_ERR_TIMEOUT: return "ESP_ERR_TIMEOUT";
    case ESP_ERR_INVALID_RESPONSE: return "ESP_ERR_INVALID_RESPONSE";
    case ESP_ERR_INVALID_CRC: return "ESP_ERR_INVALID_CRC";
    case ESP_ERR_INVALID_VERSION: return "ESP_ERR_INVALID_VERSION";
    case ESP_ERR_INVALID_MAC: return "ESP_ERR_INVALID_MAC";
    case ESP_ERR_NOT_FINISHED: return "ESP_ERR_NOT_FINISHED";
    case ESP_ERR_NOT_ALLOWED: return "ESP_ERR_NOT_ALLOWED";
    default: return "ESP_ERR_UNKNOWN";
    }
}

/* 与真机一致：表达式结果不是 ESP_OK 就打印位置并中止进程 */
#define ESP_ERROR_CHECK(x)                                                              \
    do {                                                                                \
        esp_err_t ui_sim_err_rc_ = (x);                                                 \
        if (ui_sim_err_rc_ != ESP_OK) {                                                 \
            fprintf(stderr, "[界面预览器] ESP_ERROR_CHECK 失败：%s（0x%x），位置 %s:%d\n", \
                    esp_err_to_name(ui_sim_err_rc_), (unsigned)ui_sim_err_rc_,          \
                    __FILE__, __LINE__);                                                \
            abort();                                                                    \
        }                                                                               \
    } while (0)

/* 只打印不中止的版本，表达式的值就是被检查的错误码 */
#define ESP_ERROR_CHECK_WITHOUT_ABORT(x)                                                \
    ({                                                                                  \
        esp_err_t ui_sim_err_rc_ = (x);                                                 \
        if (ui_sim_err_rc_ != ESP_OK) {                                                 \
            fprintf(stderr, "[界面预览器] 错误码检查未通过：%s（0x%x），位置 %s:%d\n",   \
                    esp_err_to_name(ui_sim_err_rc_), (unsigned)ui_sim_err_rc_,          \
                    __FILE__, __LINE__);                                                \
        }                                                                               \
        ui_sim_err_rc_;                                                                 \
    })

#ifdef __cplusplus
}
#endif
