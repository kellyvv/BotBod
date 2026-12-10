/*
 * Copyright (c) BotBod Contributors
 * 主机侧界面预览器用的 esp_check.h 最小桩：出错即记日志并返回或跳转的检查宏
 * 语义与 ESP-IDF 一致，日志经 esp_log.h 的桩输出
 * SPDX-License-Identifier: Apache-2.0
 */

#pragma once

#include "esp_err.h"
#include "esp_log.h"

/* 表达式返回的错误码不是 ESP_OK 时记录日志并把该错误码返回给调用方 */
#define ESP_RETURN_ON_ERROR(x, log_tag, format, ...)                                      \
    do {                                                                                  \
        esp_err_t ui_sim_chk_rc_ = (x);                                                   \
        if (ui_sim_chk_rc_ != ESP_OK) {                                                   \
            ESP_LOGE(log_tag, "%s(%d): " format, __func__, __LINE__, ##__VA_ARGS__);      \
            return ui_sim_chk_rc_;                                                        \
        }                                                                                 \
    } while (0)

/* 条件不成立时记录日志并返回指定错误码 */
#define ESP_RETURN_ON_FALSE(a, err_code, log_tag, format, ...)                            \
    do {                                                                                  \
        if (!(a)) {                                                                       \
            ESP_LOGE(log_tag, "%s(%d): " format, __func__, __LINE__, ##__VA_ARGS__);      \
            return (err_code);                                                            \
        }                                                                                 \
    } while (0)

/* 返回值为空类型的函数使用的版本 */
#define ESP_RETURN_VOID_ON_ERROR(x, log_tag, format, ...)                                 \
    do {                                                                                  \
        esp_err_t ui_sim_chk_rc_ = (x);                                                   \
        if (ui_sim_chk_rc_ != ESP_OK) {                                                   \
            ESP_LOGE(log_tag, "%s(%d): " format, __func__, __LINE__, ##__VA_ARGS__);      \
            return;                                                                       \
        }                                                                                 \
    } while (0)

#define ESP_RETURN_VOID_ON_FALSE(a, log_tag, format, ...)                                 \
    do {                                                                                  \
        if (!(a)) {                                                                       \
            ESP_LOGE(log_tag, "%s(%d): " format, __func__, __LINE__, ##__VA_ARGS__);      \
            return;                                                                       \
        }                                                                                 \
    } while (0)

/* 出错时把错误码存入调用方的局部变量 ret 并跳转到指定标签，与 ESP-IDF 的约定一致 */
#define ESP_GOTO_ON_ERROR(x, goto_tag, log_tag, format, ...)                              \
    do {                                                                                  \
        esp_err_t ui_sim_chk_rc_ = (x);                                                   \
        if (ui_sim_chk_rc_ != ESP_OK) {                                                   \
            ESP_LOGE(log_tag, "%s(%d): " format, __func__, __LINE__, ##__VA_ARGS__);      \
            ret = ui_sim_chk_rc_;                                                         \
            goto goto_tag;                                                                \
        }                                                                                 \
    } while (0)

#define ESP_GOTO_ON_FALSE(a, err_code, goto_tag, log_tag, format, ...)                    \
    do {                                                                                  \
        if (!(a)) {                                                                       \
            ESP_LOGE(log_tag, "%s(%d): " format, __func__, __LINE__, ##__VA_ARGS__);      \
            ret = (err_code);                                                             \
            goto goto_tag;                                                                \
        }                                                                                 \
    } while (0)
