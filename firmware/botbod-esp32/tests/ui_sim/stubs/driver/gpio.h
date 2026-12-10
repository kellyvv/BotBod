/*
 * Copyright (c) BotBod Contributors
 * BotBod 界面预览器：driver/gpio.h 的最小桩，只提供引脚编号类型与两个空操作的电平读写函数
 * SPDX-License-Identifier: Apache-2.0
 */

#ifndef UI_SIM_STUB_DRIVER_GPIO_H
#define UI_SIM_STUB_DRIVER_GPIO_H

#include <stdint.h>

#include "esp_err.h"

#ifdef __cplusplus
extern "C" {
#endif

/* 引脚编号与 ESP32-S3 一致：22 到 25 号引脚不存在，GPIO_NUM_NC 表示“未连接” */
typedef enum {
    GPIO_NUM_NC = -1,
    GPIO_NUM_0 = 0,
    GPIO_NUM_1,
    GPIO_NUM_2,
    GPIO_NUM_3,
    GPIO_NUM_4,
    GPIO_NUM_5,
    GPIO_NUM_6,
    GPIO_NUM_7,
    GPIO_NUM_8,
    GPIO_NUM_9,
    GPIO_NUM_10,
    GPIO_NUM_11,
    GPIO_NUM_12,
    GPIO_NUM_13,
    GPIO_NUM_14,
    GPIO_NUM_15,
    GPIO_NUM_16,
    GPIO_NUM_17,
    GPIO_NUM_18,
    GPIO_NUM_19,
    GPIO_NUM_20,
    GPIO_NUM_21,
    GPIO_NUM_26 = 26,
    GPIO_NUM_27,
    GPIO_NUM_28,
    GPIO_NUM_29,
    GPIO_NUM_30,
    GPIO_NUM_31,
    GPIO_NUM_32,
    GPIO_NUM_33,
    GPIO_NUM_34,
    GPIO_NUM_35,
    GPIO_NUM_36,
    GPIO_NUM_37,
    GPIO_NUM_38,
    GPIO_NUM_39,
    GPIO_NUM_40,
    GPIO_NUM_41,
    GPIO_NUM_42,
    GPIO_NUM_43,
    GPIO_NUM_44,
    GPIO_NUM_45,
    GPIO_NUM_46,
    GPIO_NUM_47,
    GPIO_NUM_48,
    GPIO_NUM_MAX,
} gpio_num_t;

/* 主机上没有真实引脚：写电平什么也不做，读电平恒为低 */
static inline esp_err_t gpio_set_level(gpio_num_t gpio_num, uint32_t level) {
    (void)gpio_num;
    (void)level;
    return ESP_OK;
}

static inline int gpio_get_level(gpio_num_t gpio_num) {
    (void)gpio_num;
    return 0;
}

#ifdef __cplusplus
}
#endif

#endif /* UI_SIM_STUB_DRIVER_GPIO_H */
