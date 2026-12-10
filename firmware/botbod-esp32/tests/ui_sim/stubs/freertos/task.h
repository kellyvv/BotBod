/*
 * Copyright (c) BotBod Contributors
 * 主机侧界面预览器用的 freertos/task.h 最小桩：延时是空操作，节拍计数取自模拟时钟
 * 预览器不运行任何任务：创建任务的接口只打印提示并返回成功，任务函数不会被执行
 * SPDX-License-Identifier: Apache-2.0
 */

#pragma once

#include "freertos/FreeRTOS.h"

#ifdef __cplusplus
extern "C" {
#endif

typedef void *TaskHandle_t;
typedef void (*TaskFunction_t)(void *);

#define tskIDLE_PRIORITY ((UBaseType_t)0)
#define tskNO_AFFINITY   ((BaseType_t)0x7FFFFFFF)

/* 延时不推进模拟时钟：时间只由驱动程序的“推进时间”循环统一推进 */
static inline void vTaskDelay(TickType_t ticks_to_delay) {
    (void)ticks_to_delay;
}

static inline BaseType_t xTaskDelayUntil(TickType_t *previous_wake_time, TickType_t time_increment) {
    if (previous_wake_time) {
        *previous_wake_time += time_increment;
    }
    return pdTRUE;
}

#define vTaskDelayUntil(previous_wake_time, time_increment) \
    ((void)xTaskDelayUntil((previous_wake_time), (time_increment)))

/* 节拍计数由模拟时钟的毫秒数换算得到，与 esp_timer_get_time 保持同一时间基准 */
static inline TickType_t xTaskGetTickCount(void) {
    return (TickType_t)((ui_sim_now_ms() * (uint64_t)configTICK_RATE_HZ) / (uint64_t)1000u);
}

static inline TickType_t xTaskGetTickCountFromISR(void) {
    return xTaskGetTickCount();
}

static inline BaseType_t xTaskCreate(TaskFunction_t task_fn, const char *name,
                                     uint32_t stack_depth, void *arg, UBaseType_t priority,
                                     TaskHandle_t *out_handle) {
    (void)task_fn;
    (void)stack_depth;
    (void)arg;
    (void)priority;
    fprintf(stderr, "[界面预览器] 提示：界面源码请求创建任务“%s”，预览器不运行任务，该任务函数不会执行\n",
            name ? name : "?");
    if (out_handle) {
        *out_handle = NULL;
    }
    return pdPASS;
}

static inline BaseType_t xTaskCreatePinnedToCore(TaskFunction_t task_fn, const char *name,
                                                 uint32_t stack_depth, void *arg,
                                                 UBaseType_t priority, TaskHandle_t *out_handle,
                                                 BaseType_t core_id) {
    (void)core_id;
    return xTaskCreate(task_fn, name, stack_depth, arg, priority, out_handle);
}

static inline void vTaskDelete(TaskHandle_t task) {
    (void)task;
}

/* 返回一个固定的非空句柄，代表预览器唯一的执行流 */
static inline TaskHandle_t xTaskGetCurrentTaskHandle(void) {
    static int ui_sim_main_task_marker;
    return (TaskHandle_t)&ui_sim_main_task_marker;
}

static inline const char *pcTaskGetName(TaskHandle_t task) {
    (void)task;
    return "ui_sim";
}

static inline UBaseType_t uxTaskGetStackHighWaterMark(TaskHandle_t task) {
    (void)task;
    return (UBaseType_t)4096u;
}

static inline void vTaskSuspendAll(void) {
}

static inline BaseType_t xTaskResumeAll(void) {
    return pdFALSE;
}

#define taskYIELD()                ((void)0)
#define taskENTER_CRITICAL(mux)    ((void)(mux))
#define taskEXIT_CRITICAL(mux)     ((void)(mux))
#define taskDISABLE_INTERRUPTS()   ((void)0)
#define taskENABLE_INTERRUPTS()    ((void)0)

#ifdef __cplusplus
}
#endif
