/*
 * Copyright (c) BotBod Contributors
 * 主机侧界面预览器用的 esp_attr.h 最小桩：把代码与数据的存放位置属性全部留空
 * 主机上不区分片内内存、外部 PSRAM 与掉电保持内存
 * SPDX-License-Identifier: Apache-2.0
 */

#pragma once

#define IRAM_ATTR
#define DRAM_ATTR
#define TCM_IRAM_ATTR
#define TCM_DRAM_ATTR
#define RTC_IRAM_ATTR
#define RTC_DATA_ATTR
#define RTC_RODATA_ATTR
#define RTC_NOINIT_ATTR
#define NOINIT_ATTR
#define EXT_RAM_BSS_ATTR
#define EXT_RAM_NOINIT_ATTR
#define COREDUMP_DRAM_ATTR

#define WORD_ALIGNED_ATTR __attribute__((aligned(4)))
#define FORCE_INLINE_ATTR static inline __attribute__((always_inline))
#define NOINLINE_ATTR __attribute__((noinline))
