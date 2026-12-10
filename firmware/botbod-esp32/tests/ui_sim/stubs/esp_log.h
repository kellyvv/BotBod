/*
 * Copyright (c) BotBod Contributors
 * 主机侧界面预览器用的 esp_log.h 最小桩：日志宏统一转给 sim_main.c 里的 ui_sim_esp_log
 * 默认只把“错误”与“警告”打印到标准错误，加 --verbose 运行时才打印“信息”及更低级别
 * SPDX-License-Identifier: Apache-2.0
 */

#pragma once

#include <stdarg.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

typedef enum {
    ESP_LOG_NONE = 0,
    ESP_LOG_ERROR,
    ESP_LOG_WARN,
    ESP_LOG_INFO,
    ESP_LOG_DEBUG,
    ESP_LOG_VERBOSE,
} esp_log_level_t;

/* 由 sim_main.c 实现：按级别过滤后带模拟时钟时间戳输出到标准错误 */
void ui_sim_esp_log(esp_log_level_t level, const char *tag, const char *fmt, ...);

/* 由 sim_main.c 实现：返回模拟时钟的毫秒数 */
uint32_t esp_log_timestamp(void);

#define ESP_LOGE(tag, fmt, ...) ui_sim_esp_log(ESP_LOG_ERROR, tag, fmt, ##__VA_ARGS__)
#define ESP_LOGW(tag, fmt, ...) ui_sim_esp_log(ESP_LOG_WARN, tag, fmt, ##__VA_ARGS__)
#define ESP_LOGI(tag, fmt, ...) ui_sim_esp_log(ESP_LOG_INFO, tag, fmt, ##__VA_ARGS__)
#define ESP_LOGD(tag, fmt, ...) ui_sim_esp_log(ESP_LOG_DEBUG, tag, fmt, ##__VA_ARGS__)
#define ESP_LOGV(tag, fmt, ...) ui_sim_esp_log(ESP_LOG_VERBOSE, tag, fmt, ##__VA_ARGS__)

/* 启动早期与中断上下文专用的日志宏在主机上没有区别，映射到同一实现 */
#define ESP_EARLY_LOGE(tag, fmt, ...) ESP_LOGE(tag, fmt, ##__VA_ARGS__)
#define ESP_EARLY_LOGW(tag, fmt, ...) ESP_LOGW(tag, fmt, ##__VA_ARGS__)
#define ESP_EARLY_LOGI(tag, fmt, ...) ESP_LOGI(tag, fmt, ##__VA_ARGS__)
#define ESP_EARLY_LOGD(tag, fmt, ...) ESP_LOGD(tag, fmt, ##__VA_ARGS__)
#define ESP_EARLY_LOGV(tag, fmt, ...) ESP_LOGV(tag, fmt, ##__VA_ARGS__)
#define ESP_DRAM_LOGE(tag, fmt, ...) ESP_LOGE(tag, fmt, ##__VA_ARGS__)
#define ESP_DRAM_LOGW(tag, fmt, ...) ESP_LOGW(tag, fmt, ##__VA_ARGS__)
#define ESP_DRAM_LOGI(tag, fmt, ...) ESP_LOGI(tag, fmt, ##__VA_ARGS__)
#define ESP_DRAM_LOGD(tag, fmt, ...) ESP_LOGD(tag, fmt, ##__VA_ARGS__)
#define ESP_DRAM_LOGV(tag, fmt, ...) ESP_LOGV(tag, fmt, ##__VA_ARGS__)

/* 运行期指定级别的日志宏 */
#define ESP_LOG_LEVEL(level, tag, fmt, ...) ui_sim_esp_log((level), tag, fmt, ##__VA_ARGS__)
#define ESP_LOG_LEVEL_LOCAL(level, tag, fmt, ...) ui_sim_esp_log((level), tag, fmt, ##__VA_ARGS__)

/* 十六进制转储类日志在预览器里没有用处，直接忽略（仍对参数求值以避免未使用警告） */
#define ESP_LOG_BUFFER_HEX(tag, buffer, len) ((void)(tag), (void)(buffer), (void)(len))
#define ESP_LOG_BUFFER_CHAR(tag, buffer, len) ((void)(tag), (void)(buffer), (void)(len))
#define ESP_LOG_BUFFER_HEXDUMP(tag, buffer, len, level) \
    ((void)(tag), (void)(buffer), (void)(len), (void)(level))

/* 按标签调整日志级别在预览器里不生效 */
static inline void esp_log_level_set(const char *tag, esp_log_level_t level) {
    (void)tag;
    (void)level;
}

static inline esp_log_level_t esp_log_level_get(const char *tag) {
    (void)tag;
    return ESP_LOG_INFO;
}

#ifdef __cplusplus
}
#endif
