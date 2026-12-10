/*
 * Copyright (c) BotBod Contributors
 * LVGL 9 内置 TLSF 内存池外部八线 PSRAM 分配器声明（0 内部 DRAM 占用）
 * SPDX-License-Identifier: Apache-2.0
 */

#pragma once

#include <stddef.h>

void *botbod_lv_psram_alloc(size_t size);
