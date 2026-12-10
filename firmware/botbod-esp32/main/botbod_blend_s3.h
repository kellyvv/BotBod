/*
 * Copyright (c) BotBod Contributors
 * ESP32-S3 IRAM + 128 位 PIE 向量化 LVGL 9 RGB565 混合加速接口
 * 通过 LV_DRAW_SW_ASM_CUSTOM_INCLUDE 注入，零修改上游 LVGL 源码
 * SPDX-License-Identifier: Apache-2.0
 */

#pragma once

#include "lvgl.h"

#ifdef __cplusplus
extern "C" {
#endif

struct _lv_draw_sw_blend_fill_dsc_t;
struct _lv_draw_sw_blend_image_dsc_t;

lv_result_t botbod_s3_color_fill_rgb565(const struct _lv_draw_sw_blend_fill_dsc_t *dsc);
lv_result_t botbod_s3_color_fill_rgb565_opa(const struct _lv_draw_sw_blend_fill_dsc_t *dsc);
lv_result_t botbod_s3_color_fill_rgb565_mask(const struct _lv_draw_sw_blend_fill_dsc_t *dsc);
lv_result_t botbod_s3_color_fill_rgb565_mask_opa(const struct _lv_draw_sw_blend_fill_dsc_t *dsc);
lv_result_t botbod_s3_rgb565_copy(const struct _lv_draw_sw_blend_image_dsc_t *dsc);

#define LV_DRAW_SW_COLOR_BLEND_TO_RGB565(dsc)              botbod_s3_color_fill_rgb565(dsc)
#define LV_DRAW_SW_COLOR_BLEND_TO_RGB565_WITH_OPA(dsc)     botbod_s3_color_fill_rgb565_opa(dsc)
#define LV_DRAW_SW_COLOR_BLEND_TO_RGB565_WITH_MASK(dsc)    botbod_s3_color_fill_rgb565_mask(dsc)
#define LV_DRAW_SW_COLOR_BLEND_TO_RGB565_MIX_MASK_OPA(dsc) botbod_s3_color_fill_rgb565_mask_opa(dsc)
#define LV_DRAW_SW_RGB565_BLEND_NORMAL_TO_RGB565(dsc)      botbod_s3_rgb565_copy(dsc)

#ifdef __cplusplus
}
#endif
