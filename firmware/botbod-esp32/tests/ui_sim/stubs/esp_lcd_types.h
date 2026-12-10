/*
 * Copyright (c) BotBod Contributors
 * BotBod 界面预览器：esp_lcd_types.h 的最小桩，只提供屏幕驱动的两个不透明句柄类型
 * SPDX-License-Identifier: Apache-2.0
 */

#ifndef UI_SIM_STUB_ESP_LCD_TYPES_H
#define UI_SIM_STUB_ESP_LCD_TYPES_H

#ifdef __cplusplus
extern "C" {
#endif

/* 主机上没有真实屏幕，这两个句柄只用来让包含它们的头文件通过编译，取值恒为空指针 */
typedef struct esp_lcd_panel_io_t *esp_lcd_panel_io_handle_t;
typedef struct esp_lcd_panel_t *esp_lcd_panel_handle_t;

#ifdef __cplusplus
}
#endif

#endif /* UI_SIM_STUB_ESP_LCD_TYPES_H */
