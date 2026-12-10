/*
 * Copyright (c) BotBod Contributors
 * 主机侧界面预览器用的 esp_random.h 最小桩：用固定种子的伪随机数代替硬件随机数
 * 这样同一场景每次渲染的结果完全相同，便于前后对比预览图
 * SPDX-License-Identifier: Apache-2.0
 */

#pragma once

#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

/* 固定种子的 xorshift32 伪随机数；每个包含本头文件的源文件各有一份独立状态 */
static inline uint32_t esp_random(void) {
    static uint32_t ui_sim_rand_state = 0x2545F491u;
    uint32_t x = ui_sim_rand_state;
    x ^= x << 13;
    x ^= x >> 17;
    x ^= x << 5;
    ui_sim_rand_state = x;
    return x;
}

static inline void esp_fill_random(void *buf, size_t len) {
    uint8_t *dst = (uint8_t *)buf;
    for (size_t i = 0; dst && i < len; ++i) {
        dst[i] = (uint8_t)(esp_random() & 0xFFu);
    }
}

#ifdef __cplusplus
}
#endif
