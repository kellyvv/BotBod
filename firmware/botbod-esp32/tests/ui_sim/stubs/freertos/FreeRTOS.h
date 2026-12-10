/*
 * Copyright (c) BotBod Contributors
 * 主机侧界面预览器用的 freertos/FreeRTOS.h 最小桩：基础类型、节拍换算宏与空的临界区宏
 * 预览器是单线程驱动，不存在任务调度，这里只保证界面源码能原样编译并保持时间换算语义
 * SPDX-License-Identifier: Apache-2.0
 */

#pragma once

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>

#ifdef __cplusplus
extern "C" {
#endif

typedef int BaseType_t;
typedef unsigned int UBaseType_t;
typedef uint32_t TickType_t;
typedef uint8_t StackType_t;

#define pdFALSE ((BaseType_t)0)
#define pdTRUE  ((BaseType_t)1)
#define pdPASS  (pdTRUE)
#define pdFAIL  (pdFALSE)

/* 系统节拍频率与固件 sdkconfig 的 CONFIG_FREERTOS_HZ 一致：1000 Hz，即 1 个节拍 1 毫秒 */
#define configTICK_RATE_HZ 1000u
#define portTICK_PERIOD_MS ((TickType_t)(1000u / configTICK_RATE_HZ))
#define portTICK_RATE_MS   portTICK_PERIOD_MS
#define portMAX_DELAY      ((TickType_t)0xffffffffUL)

#define pdMS_TO_TICKS(ms) \
    ((TickType_t)(((uint64_t)(ms) * (uint64_t)configTICK_RATE_HZ) / (uint64_t)1000u))
#define pdTICKS_TO_MS(ticks) \
    ((uint32_t)(((uint64_t)(ticks) * (uint64_t)1000u) / (uint64_t)configTICK_RATE_HZ))

/* 断言失败时打印位置并中止进程 */
#define configASSERT(x)                                                              \
    do {                                                                             \
        if (!(x)) {                                                                  \
            fprintf(stderr, "[界面预览器] configASSERT 失败：%s，位置 %s:%d\n", #x,  \
                    __FILE__, __LINE__);                                             \
            abort();                                                                 \
        }                                                                            \
    } while (0)

/* 自旋锁与临界区：单线程下没有并发，全部是空操作 */
typedef struct {
    int unused;
} portMUX_TYPE;

#define portMUX_INITIALIZER_UNLOCKED {0}
#define portENTER_CRITICAL(mux)      ((void)(mux))
#define portEXIT_CRITICAL(mux)       ((void)(mux))
#define portENTER_CRITICAL_ISR(mux)  ((void)(mux))
#define portEXIT_CRITICAL_ISR(mux)   ((void)(mux))
#define portENTER_CRITICAL_SAFE(mux) ((void)(mux))
#define portEXIT_CRITICAL_SAFE(mux)  ((void)(mux))
#define portYIELD_FROM_ISR(...)      ((void)0)

/* 预览器只有一个执行流：核心编号恒为 0，且永远不处于中断上下文 */
static inline BaseType_t xPortGetCoreID(void) {
    return 0;
}

static inline BaseType_t xPortInIsrContext(void) {
    return pdFALSE;
}

/* 由 sim_main.c 实现：返回模拟时钟的毫秒数，供节拍计数换算使用 */
uint64_t ui_sim_now_ms(void);

#ifdef __cplusplus
}
#endif
