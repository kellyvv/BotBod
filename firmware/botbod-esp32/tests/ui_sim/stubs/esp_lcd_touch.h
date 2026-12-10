/*
 * Copyright (c) BotBod Contributors
 * BotBod 界面预览器：esp_lcd_touch.h 的最小桩，只提供触摸控制器的不透明句柄类型
 * SPDX-License-Identifier: Apache-2.0
 */

#ifndef UI_SIM_STUB_ESP_LCD_TOUCH_H
#define UI_SIM_STUB_ESP_LCD_TOUCH_H

#include "esp_err.h"
#include "esp_lcd_types.h"

#ifdef __cplusplus
extern "C" {
#endif

/* 预览器的触摸由 sim_main.c 里的模拟触点提供，这个句柄只用来让包含它的头文件通过编译 */
typedef struct esp_lcd_touch_s esp_lcd_touch_t;
typedef esp_lcd_touch_t *esp_lcd_touch_handle_t;

#ifdef __cplusplus
}
#endif

#endif /* UI_SIM_STUB_ESP_LCD_TOUCH_H */
