/*
 * Copyright (c) BotBod Contributors
 * 主机侧界面预览器用的 freertos/semphr.h 最小桩：互斥锁、递归互斥锁、二值与计数信号量
 *
 * 预览器是单线程驱动，这里不用真正的线程同步原语，而是用计数模拟持有状态：
 *   - 正常的“加锁、解锁”成对调用与真机表现一致；
 *   - 同一执行流对普通互斥锁重复加锁、或无限期等待一个没人释放的信号量，在真机上会死锁，
 *     这里改为打印中文说明并中止进程，比让预览器卡死更容易定位问题。
 * SPDX-License-Identifier: Apache-2.0
 */

#pragma once

#include "freertos/FreeRTOS.h"

#ifdef __cplusplus
extern "C" {
#endif

/* 信号量种类 */
#define UI_SIM_SEM_MUTEX     0u
#define UI_SIM_SEM_RECURSIVE 1u
#define UI_SIM_SEM_BINARY    2u
#define UI_SIM_SEM_COUNTING  3u

/* 静态信号量的存储体；互斥锁的 count 表示持有深度，信号量的 count 表示可用数量 */
typedef struct ui_sim_semaphore {
    uint8_t kind;
    uint8_t heap_allocated;
    uint32_t count;
    uint32_t max_count;
} StaticSemaphore_t;

typedef StaticSemaphore_t *SemaphoreHandle_t;

static inline void ui_sim_sem_fatal(const char *reason) {
    fprintf(stderr, "[界面预览器] 信号量使用错误：%s\n", reason);
    abort();
}

static inline SemaphoreHandle_t ui_sim_sem_init(StaticSemaphore_t *storage, uint8_t kind,
                                                uint32_t max_count, uint32_t initial_count) {
    bool heap_allocated = false;
    if (!storage) {
        storage = (StaticSemaphore_t *)calloc(1, sizeof(*storage));
        if (!storage) {
            return NULL;
        }
        heap_allocated = true;
    }
    storage->kind = kind;
    storage->heap_allocated = heap_allocated ? 1u : 0u;
    storage->max_count = max_count;
    storage->count = initial_count;
    return storage;
}

/* ---------------- 创建与销毁 ---------------- */

static inline SemaphoreHandle_t xSemaphoreCreateMutex(void) {
    return ui_sim_sem_init(NULL, UI_SIM_SEM_MUTEX, 1u, 0u);
}

static inline SemaphoreHandle_t xSemaphoreCreateMutexStatic(StaticSemaphore_t *storage) {
    return storage ? ui_sim_sem_init(storage, UI_SIM_SEM_MUTEX, 1u, 0u) : NULL;
}

static inline SemaphoreHandle_t xSemaphoreCreateRecursiveMutex(void) {
    return ui_sim_sem_init(NULL, UI_SIM_SEM_RECURSIVE, UINT32_MAX, 0u);
}

static inline SemaphoreHandle_t xSemaphoreCreateRecursiveMutexStatic(StaticSemaphore_t *storage) {
    return storage ? ui_sim_sem_init(storage, UI_SIM_SEM_RECURSIVE, UINT32_MAX, 0u) : NULL;
}

/* 与真机一致：二值信号量创建后处于“空”状态，必须先释放一次才能获取 */
static inline SemaphoreHandle_t xSemaphoreCreateBinary(void) {
    return ui_sim_sem_init(NULL, UI_SIM_SEM_BINARY, 1u, 0u);
}

static inline SemaphoreHandle_t xSemaphoreCreateBinaryStatic(StaticSemaphore_t *storage) {
    return storage ? ui_sim_sem_init(storage, UI_SIM_SEM_BINARY, 1u, 0u) : NULL;
}

static inline SemaphoreHandle_t xSemaphoreCreateCounting(UBaseType_t max_count,
                                                         UBaseType_t initial_count) {
    if (max_count == 0 || initial_count > max_count) {
        return NULL;
    }
    return ui_sim_sem_init(NULL, UI_SIM_SEM_COUNTING, max_count, initial_count);
}

static inline SemaphoreHandle_t xSemaphoreCreateCountingStatic(UBaseType_t max_count,
                                                               UBaseType_t initial_count,
                                                               StaticSemaphore_t *storage) {
    if (!storage || max_count == 0 || initial_count > max_count) {
        return NULL;
    }
    return ui_sim_sem_init(storage, UI_SIM_SEM_COUNTING, max_count, initial_count);
}

static inline void vSemaphoreDelete(SemaphoreHandle_t sem) {
    if (sem && sem->heap_allocated) {
        free(sem);
    }
}

/* ---------------- 获取与释放 ---------------- */

static inline BaseType_t xSemaphoreTakeRecursive(SemaphoreHandle_t sem, TickType_t ticks_to_wait) {
    (void)ticks_to_wait;
    if (!sem) {
        return pdFALSE;
    }
    sem->count++;
    return pdTRUE;
}

static inline BaseType_t xSemaphoreGiveRecursive(SemaphoreHandle_t sem) {
    if (!sem || sem->count == 0) {
        return pdFALSE;
    }
    sem->count--;
    return pdTRUE;
}

static inline BaseType_t xSemaphoreTake(SemaphoreHandle_t sem, TickType_t ticks_to_wait) {
    if (!sem) {
        return pdFALSE;
    }
    if (sem->kind == UI_SIM_SEM_RECURSIVE) {
        return xSemaphoreTakeRecursive(sem, ticks_to_wait);
    }
    if (sem->kind == UI_SIM_SEM_MUTEX) {
        if (sem->count == 0) {
            sem->count = 1;
            return pdTRUE;
        }
        if (ticks_to_wait == portMAX_DELAY) {
            ui_sim_sem_fatal("同一执行流对普通互斥锁重复加锁且无限期等待，真机上会死锁；"
                             "请检查是否漏了解锁，或者改用递归互斥锁");
        }
        return pdFALSE;
    }
    if (sem->count > 0) {
        sem->count--;
        return pdTRUE;
    }
    if (ticks_to_wait == portMAX_DELAY) {
        ui_sim_sem_fatal("无限期等待一个当前不可用的信号量；预览器是单线程，"
                         "没有其它任务会释放它，继续等下去只会卡死");
    }
    return pdFALSE;
}

static inline BaseType_t xSemaphoreGive(SemaphoreHandle_t sem) {
    if (!sem) {
        return pdFALSE;
    }
    if (sem->kind == UI_SIM_SEM_RECURSIVE) {
        return xSemaphoreGiveRecursive(sem);
    }
    if (sem->kind == UI_SIM_SEM_MUTEX) {
        if (sem->count == 0) {
            return pdFALSE;
        }
        sem->count = 0;
        return pdTRUE;
    }
    if (sem->count >= sem->max_count) {
        return pdFALSE;
    }
    sem->count++;
    return pdTRUE;
}

/* 中断上下文版本：预览器没有中断，行为等同于不等待的普通版本 */
static inline BaseType_t xSemaphoreTakeFromISR(SemaphoreHandle_t sem,
                                               BaseType_t *higher_priority_task_woken) {
    if (higher_priority_task_woken) {
        *higher_priority_task_woken = pdFALSE;
    }
    return xSemaphoreTake(sem, 0);
}

static inline BaseType_t xSemaphoreGiveFromISR(SemaphoreHandle_t sem,
                                               BaseType_t *higher_priority_task_woken) {
    if (higher_priority_task_woken) {
        *higher_priority_task_woken = pdFALSE;
    }
    return xSemaphoreGive(sem);
}

/* 与真机一致：互斥锁空闲时返回 1、被持有时返回 0；信号量返回当前可用数量 */
static inline UBaseType_t uxSemaphoreGetCount(SemaphoreHandle_t sem) {
    if (!sem) {
        return 0;
    }
    if (sem->kind == UI_SIM_SEM_MUTEX || sem->kind == UI_SIM_SEM_RECURSIVE) {
        return sem->count == 0 ? 1u : 0u;
    }
    return (UBaseType_t)sem->count;
}

#ifdef __cplusplus
}
#endif
