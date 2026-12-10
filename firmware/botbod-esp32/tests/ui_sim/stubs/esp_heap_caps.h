/*
 * Copyright (c) BotBod Contributors
 * 主机侧界面预览器用的 esp_heap_caps.h 最小桩：按能力位分配内存的接口直接映射到 C 标准库
 * 主机上不区分内部内存与外部 PSRAM，能力位参数一律忽略
 * SPDX-License-Identifier: Apache-2.0
 */

#pragma once

#include <stddef.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>

#ifdef __cplusplus
extern "C" {
#endif

/* 内存能力位，取值与 ESP-IDF 一致 */
#define MALLOC_CAP_EXEC           (1u << 0)
#define MALLOC_CAP_32BIT          (1u << 1)
#define MALLOC_CAP_8BIT           (1u << 2)
#define MALLOC_CAP_DMA            (1u << 3)
#define MALLOC_CAP_SPIRAM         (1u << 10)
#define MALLOC_CAP_INTERNAL       (1u << 11)
#define MALLOC_CAP_DEFAULT        (1u << 12)
#define MALLOC_CAP_IRAM_8BIT      (1u << 13)
#define MALLOC_CAP_RETENTION      (1u << 14)
#define MALLOC_CAP_RTCRAM         (1u << 15)
#define MALLOC_CAP_TCM            (1u << 16)
#define MALLOC_CAP_DMA_DESC_AHB   (1u << 17)
#define MALLOC_CAP_DMA_DESC_AXI   (1u << 18)
#define MALLOC_CAP_CACHE_ALIGNED  (1u << 19)
#define MALLOC_CAP_SIMD           (1u << 20)
#define MALLOC_CAP_INVALID        (1u << 31)

static inline void *heap_caps_malloc(size_t size, uint32_t caps) {
    (void)caps;
    return malloc(size);
}

static inline void *heap_caps_calloc(size_t n, size_t size, uint32_t caps) {
    (void)caps;
    return calloc(n, size);
}

static inline void *heap_caps_realloc(void *ptr, size_t size, uint32_t caps) {
    (void)caps;
    return realloc(ptr, size);
}

/* 对齐分配：与真机一致，对齐值不是 2 的幂时返回空指针；返回的内存同样用 heap_caps_free 释放 */
static inline void *heap_caps_aligned_alloc(size_t alignment, size_t size, uint32_t caps) {
    (void)caps;
    if (alignment == 0 || (alignment & (alignment - 1u)) != 0) {
        return NULL;
    }
    if (alignment < sizeof(void *)) {
        alignment = sizeof(void *);
    }
    void *ptr = NULL;
    if (posix_memalign(&ptr, alignment, size ? size : 1u) != 0) {
        return NULL;
    }
    return ptr;
}

static inline void *heap_caps_aligned_calloc(size_t alignment, size_t n, size_t size,
                                             uint32_t caps) {
    if (size != 0 && n > SIZE_MAX / size) {
        return NULL;
    }
    void *ptr = heap_caps_aligned_alloc(alignment, n * size, caps);
    if (ptr) {
        memset(ptr, 0, n * size);
    }
    return ptr;
}

static inline void heap_caps_free(void *ptr) {
    free(ptr);
}

static inline void heap_caps_aligned_free(void *ptr) {
    free(ptr);
}

/* 剩余内存查询返回固定值：外部 PSRAM 约 6 MiB，其它约 256 KiB，只为让界面上的数字看起来合理 */
static inline size_t heap_caps_get_free_size(uint32_t caps) {
    return (caps & MALLOC_CAP_SPIRAM) ? (size_t)(6u * 1024u * 1024u) : (size_t)(256u * 1024u);
}

static inline size_t heap_caps_get_minimum_free_size(uint32_t caps) {
    return heap_caps_get_free_size(caps);
}

static inline size_t heap_caps_get_largest_free_block(uint32_t caps) {
    return heap_caps_get_free_size(caps);
}

static inline size_t heap_caps_get_total_size(uint32_t caps) {
    return (caps & MALLOC_CAP_SPIRAM) ? (size_t)(8u * 1024u * 1024u) : (size_t)(512u * 1024u);
}

#ifdef __cplusplus
}
#endif
