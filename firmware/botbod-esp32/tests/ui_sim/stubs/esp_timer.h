/*
 * Copyright (c) BotBod Contributors
 * 主机侧界面预览器用的 esp_timer.h 最小桩：只提供读取时间的接口
 * 时间来自 sim_main.c 里由驱动手动推进的模拟时钟，与 LVGL 的节拍是同一个时钟
 * SPDX-License-Identifier: Apache-2.0
 */

#pragma once

#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

/* 返回模拟时钟的微秒数（等于模拟毫秒数乘以 1000），由 sim_main.c 实现 */
int64_t esp_timer_get_time(void);

#ifdef __cplusplus
}
#endif
