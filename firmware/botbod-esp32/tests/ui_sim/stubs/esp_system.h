/*
 * Copyright (c) BotBod Contributors
 * 主机侧界面预览器用的 esp_system.h 最小桩：重启请求只打印提示，剩余内存返回固定值
 * SPDX-License-Identifier: Apache-2.0
 */

#pragma once

#include <stdint.h>
#include <stdio.h>

#include "esp_err.h"

#ifdef __cplusplus
extern "C" {
#endif

/* 真机上会立即重启且不再返回；预览器里只打印提示并继续运行，方便截取重启前的画面 */
static inline void esp_restart(void) {
    fprintf(stderr, "[界面预览器] 提示：界面源码请求重启设备，预览器忽略该请求并继续运行\n");
}

static inline uint32_t esp_get_free_heap_size(void) {
    return 256u * 1024u;
}

static inline uint32_t esp_get_minimum_free_heap_size(void) {
    return 256u * 1024u;
}

#ifdef __cplusplus
}
#endif
