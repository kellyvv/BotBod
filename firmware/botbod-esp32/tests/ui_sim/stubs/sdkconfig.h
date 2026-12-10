/*
 * Copyright (c) BotBod Contributors
 * 主机侧界面预览器用的 sdkconfig.h 最小桩
 * 只收录界面源码可能用来做条件编译的少量基础配置；界面源码若依赖更多 CONFIG_ 开头的宏，
 * 请对照固件工程的 sdkconfig 把需要的那几项补到这里
 * SPDX-License-Identifier: Apache-2.0
 */

#pragma once

#define CONFIG_IDF_TARGET "esp32s3"
#define CONFIG_IDF_TARGET_ESP32S3 1
#define CONFIG_FREERTOS_HZ 1000
#define CONFIG_SPIRAM 1
