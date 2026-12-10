/*
 * Copyright (c) BotBod Contributors
 * BotBod 主机侧 LVGL 界面渲染预览器专用的 LVGL 9.5 配置
 *
 * 以 managed_components/lvgl__lvgl/lv_conf_template.h 为蓝本，凡是会影响渲染结果的取值
 * 都与固件工程 sdkconfig 里 CONFIG_LV_ 开头的配置逐项对齐；只有下面三处不跟随固件：
 *   1. LV_USE_OS：主机预览器是单线程驱动，固定取 LV_OS_NONE，不管固件选用哪种操作系统适配；
 *   2. LV_USE_LOG：固件关闭日志，主机打开“警告”级别，用来在终端暴露缺字、找不到页面等问题；
 *   3. 断言：固件把断言全部关闭，主机保留空指针与内存分配失败两项检查，
 *      断言失败时立即中止进程并交给构建脚本报错。
 * 这三处都不改变任何一个像素的渲染结果。
 *
 * 固件的配置调整以后，构建脚本每次运行都会把两边取值为开关或整数的同名配置项逐项比较，
 * 发现不一致就提示到这里同步。
 *
 * 本文件未列出的配置项一律沿用 lv_conf_internal.h 给出的默认值。
 * SPDX-License-Identifier: Apache-2.0
 */

#ifndef LV_CONF_H
#define LV_CONF_H

/*====================
 * 颜色
 *====================*/

/* 色深 16 位，即 RGB565，与 466x466 圆形 AMOLED 屏的帧缓冲格式一致 */
#define LV_COLOR_DEPTH 16

/*====================
 * 标准库封装
 *====================*/

/* 内存分配、字符串与格式化输出全部走 C 标准库，与固件的 CLIB 选项一致 */
#define LV_USE_STDLIB_MALLOC    LV_STDLIB_CLIB
#define LV_USE_STDLIB_STRING    LV_STDLIB_CLIB
#define LV_USE_STDLIB_SPRINTF   LV_STDLIB_CLIB

#define LV_STDINT_INCLUDE       <stdint.h>
#define LV_STDDEF_INCLUDE       <stddef.h>
#define LV_STDBOOL_INCLUDE      <stdbool.h>
#define LV_INTTYPES_INCLUDE     <inttypes.h>
#define LV_LIMITS_INCLUDE       <limits.h>
#define LV_STDARG_INCLUDE       <stdarg.h>

/*====================
 * 硬件抽象层
 *====================*/

/*
 * 默认刷新周期与输入设备读取周期（毫秒），与固件 sdkconfig.defaults 里的
 * CONFIG_LV_DEF_REFR_PERIOD 一致。固件调整这个值以后，构建脚本会提示这里需要同步。
 */
#define LV_DEF_REFR_PERIOD  10

/* 默认像素密度，主题里按密度缩放的尺寸依赖它，与固件一致 */
#define LV_DPI_DEF 130

/*====================
 * 操作系统
 *====================*/

/* 主机预览器在单线程里手动推进模拟时钟并调用 lv_timer_handler，不需要任何操作系统适配 */
#define LV_USE_OS   LV_OS_NONE

/*====================
 * 渲染
 *====================*/

/* 绘图缓冲的行对齐与起始地址对齐（字节） */
#define LV_DRAW_BUF_STRIDE_ALIGN                1
#define LV_DRAW_BUF_ALIGN                       4

/* 变换不使用矩阵 */
#define LV_DRAW_TRANSFORM_USE_MATRIX            0

/* 带透明度的图层分块渲染时每块的目标缓冲大小（字节）与图层内存上限（0 表示不限） */
#define LV_DRAW_LAYER_SIMPLE_BUF_SIZE    (24 * 1024)
#define LV_DRAW_LAYER_MAX_MEMORY 0

/* 绘图线程参数：无操作系统时不会创建线程，仅为与固件取值保持一致 */
#define LV_DRAW_THREAD_STACK_SIZE    (8 * 1024)
#define LV_DRAW_THREAD_PRIO LV_THREAD_PRIO_HIGH

/* 软件渲染器：固件在 ESP32-S3 上同样只用软件渲染，主机渲染结果因此可以逐像素对应 */
#define LV_USE_DRAW_SW 1
#if LV_USE_DRAW_SW == 1
    /*
     * 软件渲染支持的颜色格式，与固件一致：固件为了省程序空间只保留下面取值为 1 的四种。
     * 界面如果用到了被关掉的格式，对应的图片或图层在真机上画不出来，预览器这里同样画不出来，
     * 并且会在终端打印 LVGL 警告。
     */
    #define LV_DRAW_SW_SUPPORT_RGB565       1
    #define LV_DRAW_SW_SUPPORT_RGB565_SWAPPED       0
    #define LV_DRAW_SW_SUPPORT_RGB565A8     0
    #define LV_DRAW_SW_SUPPORT_RGB888       1
    #define LV_DRAW_SW_SUPPORT_XRGB8888     0
    #define LV_DRAW_SW_SUPPORT_ARGB8888     1
    #define LV_DRAW_SW_SUPPORT_ARGB8888_PREMULTIPLIED 0
    #define LV_DRAW_SW_SUPPORT_L8           0
    #define LV_DRAW_SW_SUPPORT_AL88         0
    #define LV_DRAW_SW_SUPPORT_A8           1
    #define LV_DRAW_SW_SUPPORT_I1           0

    /* 单色格式的亮度阈值 */
    #define LV_DRAW_SW_I1_LUM_THRESHOLD 127

    /* 绘图单元数量：1 表示不做并行渲染 */
    #define LV_DRAW_SW_DRAW_UNIT_CNT    1

    #define LV_USE_DRAW_ARM2D_SYNC      0
    #define LV_USE_NATIVE_HELIUM_ASM    0

    /* 启用圆角、阴影、斜线、圆弧等复杂图形的软件绘制 */
    #define LV_DRAW_SW_COMPLEX          1
    #if LV_DRAW_SW_COMPLEX == 1
        /* 阴影缓存关闭、圆角缓存 8 项，与固件一致 */
        #define LV_DRAW_SW_SHADOW_CACHE_SIZE 0
        #define LV_DRAW_SW_CIRCLE_CACHE_SIZE 8
    #endif

    /* 主机侧关闭汇编走等效纯 C 混合路径（固件启用 ESP32-S3 自定义汇编宏，像素结果一致） */
    #define LV_USE_DRAW_SW_ASM     LV_DRAW_SW_ASM_NONE

    /* 不启用复杂渐变（径向、锥形等） */
    #define LV_USE_DRAW_SW_COMPLEX_GRADIENTS    0
#endif

/* 以下硬件加速渲染后端主机上全部关闭 */
#define LV_USE_NEMA_GFX 0
#define LV_USE_PXP 0
#define LV_USE_G2D 0
#define LV_USE_DRAW_DAVE2D 0
#define LV_USE_DRAW_SDL 0
#define LV_USE_DRAW_VG_LITE 0
#define LV_USE_DRAW_DMA2D 0
#define LV_USE_DRAW_OPENGLES 0
#define LV_USE_PPA  0
#define LV_USE_DRAW_EVE 0
#define LV_USE_DRAW_NANOVG 0

/*====================
 * 日志
 *====================*/

/* 主机上打开“警告”及以上级别的日志，由 sim_main.c 注册的回调去重后输出到标准错误 */
#define LV_USE_LOG 1
#if LV_USE_LOG
    #define LV_LOG_LEVEL LV_LOG_LEVEL_WARN

    /* 不直接调用 printf，统一交给注册的回调处理 */
    #define LV_LOG_PRINTF 0

    /* 日志附带源文件名与行号；不带时间戳，这样同一条日志的文本完全相同，回调里才能去重 */
    #define LV_LOG_USE_TIMESTAMP 0
    #define LV_LOG_USE_FILE_LINE 1

    /* 各模块的跟踪级日志全部关闭 */
    #define LV_LOG_TRACE_MEM        0
    #define LV_LOG_TRACE_TIMER      0
    #define LV_LOG_TRACE_INDEV      0
    #define LV_LOG_TRACE_DISP_REFR  0
    #define LV_LOG_TRACE_EVENT      0
    #define LV_LOG_TRACE_OBJ_CREATE 0
    #define LV_LOG_TRACE_LAYOUT     0
    #define LV_LOG_TRACE_ANIM       0
    #define LV_LOG_TRACE_CACHE      0
#endif

/*====================
 * 断言
 *====================*/

/*
 * 固件为了省时间把断言全部关掉了；预览器是开发工具，保留空指针与内存分配失败两项检查，
 * 界面代码把空对象传给 LVGL 时能当场发现。其余较慢的检查关闭。
 */
#define LV_USE_ASSERT_NULL          1
#define LV_USE_ASSERT_MALLOC        1
#define LV_USE_ASSERT_STYLE         0
#define LV_USE_ASSERT_MEM_INTEGRITY 0
#define LV_USE_ASSERT_OBJ           0

/* 断言失败时先由日志回调打印出错表达式与位置，再立即中止进程，构建脚本会把它报告为场景崩溃 */
#define LV_ASSERT_HANDLER_INCLUDE <stdlib.h>
#define LV_ASSERT_HANDLER abort();

/*====================
 * 调试
 *====================*/

#define LV_USE_REFR_DEBUG 0
#define LV_USE_LAYER_DEBUG 0
#define LV_USE_PARALLEL_DRAW_DEBUG 0

/*====================
 * 其它功能
 *====================*/

#define LV_ENABLE_GLOBAL_CUSTOM 0

/* 图像缓存与图像头缓存关闭 */
#define LV_CACHE_DEF_SIZE       0
#define LV_IMAGE_HEADER_CACHE_DEF_CNT 0

/* 每个渐变允许的色标数量 */
#define LV_GRADIENT_MAX_STOPS   2

/* 颜色混合的取整偏移：固件为 128（四舍五入），必须一致，否则半透明混合会有一级灰度的偏差 */
#define LV_COLOR_MIX_ROUND_OFS  128

#define LV_OBJ_STYLE_CACHE      0
#define LV_USE_OBJ_ID           0
#define LV_USE_OBJ_NAME         0
#define LV_OBJ_ID_AUTO_ASSIGN   LV_USE_OBJ_ID
#define LV_USE_OBJ_ID_BUILTIN   0
#define LV_USE_OBJ_PROPERTY 0
#define LV_USE_OBJ_PROPERTY_NAME 0
#define LV_USE_GESTURE_RECOGNITION 0

/*====================
 * 编译器相关
 *====================*/

/* 主机与 ESP32-S3 都是小端 */
#define LV_BIG_ENDIAN_SYSTEM 0

/* 各类函数与数据的附加属性在主机上全部留空 */
#define LV_ATTRIBUTE_TICK_INC
#define LV_ATTRIBUTE_TIMER_HANDLER
#define LV_ATTRIBUTE_FLUSH_READY
#define LV_ATTRIBUTE_MEM_ALIGN_SIZE 1
#define LV_ATTRIBUTE_MEM_ALIGN
#define LV_ATTRIBUTE_LARGE_CONST
#define LV_ATTRIBUTE_LARGE_RAM_ARRAY
#define LV_ATTRIBUTE_FAST_MEM
#define LV_EXPORT_CONST_INT(int_value) struct _silence_gcc_warning
#define LV_ATTRIBUTE_EXTERN_DATA

/* 不使用浮点坐标与矩阵 */
#define LV_USE_FLOAT            0
#define LV_USE_MATRIX           0

#ifndef LV_USE_PRIVATE_API
    #define LV_USE_PRIVATE_API  0
#endif

/*====================
 * 字体
 *====================*/

/* 内置字体只启用 16 号（关闭未使用的 14 号省 13 KB），与固件一致；中文字库由 main/botbod_font_*.c 提供 */
#define LV_FONT_MONTSERRAT_8  0
#define LV_FONT_MONTSERRAT_10 0
#define LV_FONT_MONTSERRAT_12 0
#define LV_FONT_MONTSERRAT_14 0
#define LV_FONT_MONTSERRAT_16 1
#define LV_FONT_MONTSERRAT_18 0
#define LV_FONT_MONTSERRAT_20 0
#define LV_FONT_MONTSERRAT_22 0
#define LV_FONT_MONTSERRAT_24 0
#define LV_FONT_MONTSERRAT_26 0
#define LV_FONT_MONTSERRAT_28 0
#define LV_FONT_MONTSERRAT_30 0
#define LV_FONT_MONTSERRAT_32 0
#define LV_FONT_MONTSERRAT_34 0
#define LV_FONT_MONTSERRAT_36 0
#define LV_FONT_MONTSERRAT_38 0
#define LV_FONT_MONTSERRAT_40 0
#define LV_FONT_MONTSERRAT_42 0
#define LV_FONT_MONTSERRAT_44 0
#define LV_FONT_MONTSERRAT_46 0
#define LV_FONT_MONTSERRAT_48 0

#define LV_FONT_MONTSERRAT_28_COMPRESSED    0
#define LV_FONT_DEJAVU_16_PERSIAN_HEBREW    0
#define LV_FONT_SOURCE_HAN_SANS_SC_14_CJK   0
#define LV_FONT_SOURCE_HAN_SANS_SC_16_CJK   0
#define LV_FONT_UNSCII_8  0
#define LV_FONT_UNSCII_16 0

/* 界面源码自行用 extern 声明自有字库，这里不需要额外声明 */
#define LV_FONT_CUSTOM_DECLARE

/* 默认字体（与固件 CONFIG_LV_FONT_DEFAULT_MONTSERRAT_16=y 对齐） */
#define LV_FONT_DEFAULT &lv_font_montserrat_16

/* 字库格式选项必须与固件一致，否则自有字库里字形描述结构体的位域布局会对不上 */
#define LV_FONT_FMT_TXT_LARGE 0
#define LV_USE_FONT_COMPRESSED 1

/* 缺字时画占位方框：与固件一致，预览图里出现方框就说明真机上同样缺这个字 */
#define LV_USE_FONT_PLACEHOLDER 1

/*====================
 * 文本
 *====================*/

#define LV_TXT_ENC LV_TXT_ENC_UTF8

/* 允许在这些字符处换行：取固件 sdkconfig 中的值（比模板少一个右方括号） */
#define LV_TXT_BREAK_CHARS " ,.;:-_)}"

#define LV_TXT_LINE_BREAK_LONG_LEN 0
#define LV_TXT_LINE_BREAK_LONG_PRE_MIN_LEN 3
#define LV_TXT_LINE_BREAK_LONG_POST_MIN_LEN 3

/* 不启用双向文本与阿拉伯文、波斯文连写 */
#define LV_USE_BIDI 0
#define LV_USE_ARABIC_PERSIAN_CHARS 0

/* 文本内联改色命令的引导字符 */
#define LV_TXT_COLOR_CMD "#"

/*====================
 * 控件
 *====================*/

#define LV_WIDGETS_HAS_DEFAULT_VALUE  1

/* 固件启用的控件全部启用，保证界面源码改用其它控件时仍能直接编译 */
#define LV_USE_ANIMIMG    1
#define LV_USE_ARC        1
#define LV_USE_ARCLABEL   1
#define LV_USE_BAR        1
#define LV_USE_BUTTON        1
#define LV_USE_BUTTONMATRIX  1

#define LV_USE_CALENDAR   1
#if LV_USE_CALENDAR
    #define LV_CALENDAR_WEEK_STARTS_MONDAY 0
    #if LV_CALENDAR_WEEK_STARTS_MONDAY
        #define LV_CALENDAR_DEFAULT_DAY_NAMES {"Mo", "Tu", "We", "Th", "Fr", "Sa", "Su"}
    #else
        #define LV_CALENDAR_DEFAULT_DAY_NAMES {"Su", "Mo", "Tu", "We", "Th", "Fr", "Sa"}
    #endif
    #define LV_CALENDAR_DEFAULT_MONTH_NAMES {"January", "February", "March",  "April", "May",  "June", "July", "August", "September", "October", "November", "December"}
    #define LV_USE_CALENDAR_HEADER_ARROW 1
    #define LV_USE_CALENDAR_HEADER_DROPDOWN 1
    #define LV_USE_CALENDAR_CHINESE 0
#endif

#define LV_USE_CANVAS     1
#define LV_USE_CHART      1
#define LV_USE_CHECKBOX   1
#define LV_USE_DROPDOWN   1
#define LV_USE_IMAGE      1
#define LV_USE_IMAGEBUTTON     1
#define LV_USE_KEYBOARD   1

#define LV_USE_LABEL      1
#if LV_USE_LABEL
    #define LV_LABEL_TEXT_SELECTION 1
    #define LV_LABEL_LONG_TXT_HINT 1
    #define LV_LABEL_WAIT_CHAR_COUNT 3
#endif

#define LV_USE_LED        1
#define LV_USE_LINE       1
#define LV_USE_LIST       1
#define LV_USE_LOTTIE     0
#define LV_USE_MENU       1
#define LV_USE_MSGBOX     1
#define LV_USE_ROLLER     1
#define LV_USE_SCALE      1
#define LV_USE_SLIDER     1

#define LV_USE_SPAN       1
#if LV_USE_SPAN
    #define LV_SPAN_SNIPPET_STACK_SIZE 64
#endif

#define LV_USE_SPINBOX    1
#define LV_USE_SPINNER    1
#define LV_USE_SWITCH     1
#define LV_USE_TABLE      1
#define LV_USE_TABVIEW    1

#define LV_USE_TEXTAREA   1
#if LV_USE_TEXTAREA != 0
    #define LV_TEXTAREA_DEF_PWD_SHOW_TIME 1500
#endif

#define LV_USE_TILEVIEW   1
#define LV_USE_WIN        1
#define LV_USE_3DTEXTURE  0

/*====================
 * 主题
 *====================*/

/* 默认主题：浅色、关闭按下放大、过渡 80 毫秒，与固件一致；它决定按钮、滑块、开关的默认外观 */
#define LV_USE_THEME_DEFAULT 1
#if LV_USE_THEME_DEFAULT
    #define LV_THEME_DEFAULT_DARK 0
    #define LV_THEME_DEFAULT_GROW 0
    #define LV_THEME_DEFAULT_TRANSITION_TIME 80
#endif

#define LV_USE_THEME_SIMPLE 1
#define LV_USE_THEME_MONO 0

/*====================
 * 布局
 *====================*/

#define LV_USE_FLEX 1
#define LV_USE_GRID 1

/*====================
 * 第三方库：主机预览不需要，全部关闭
 *====================*/

#define LV_FS_DEFAULT_DRIVER_LETTER '\0'
#define LV_USE_FS_STDIO 0
#define LV_USE_FS_POSIX 0
#define LV_USE_FS_WIN32 0
#define LV_USE_FS_FATFS 0
#define LV_USE_FS_MEMFS 0
#define LV_USE_FS_LITTLEFS 0
#define LV_USE_FS_ARDUINO_ESP_LITTLEFS 0
#define LV_USE_FS_ARDUINO_SD 0
#define LV_USE_FS_UEFI 0
#define LV_USE_FS_FROGFS 0

#define LV_USE_LODEPNG 0
#define LV_USE_LIBPNG 0
#define LV_USE_BMP 0
#define LV_USE_TJPGD 0
#define LV_USE_LIBJPEG_TURBO 0
#define LV_USE_LIBWEBP 0
#define LV_USE_GIF 0
#define LV_USE_GSTREAMER 0
#define LV_BIN_DECODER_RAM_LOAD 0
#define LV_USE_RLE 0
#define LV_USE_QRCODE 0
#define LV_USE_BARCODE 0
#define LV_USE_FREETYPE 0
#define LV_USE_TINY_TTF 0
#define LV_USE_RLOTTIE 0
#define LV_USE_GLTF  0
#define LV_USE_VECTOR_GRAPHIC  0
#define LV_USE_THORVG_INTERNAL 0
#define LV_USE_THORVG_EXTERNAL 0
#define LV_USE_NANOVG 0
#define LV_USE_LZ4_INTERNAL  0
#define LV_USE_LZ4_EXTERNAL  0
#define LV_USE_SVG 0
#define LV_USE_SVG_ANIMATION 0
#define LV_USE_SVG_DEBUG 0
#define LV_USE_FFMPEG 0

/*====================
 * 其它组件
 *====================*/

#define LV_USE_SNAPSHOT 0
#define LV_USE_SYSMON   0
#define LV_USE_PROFILER 0
#define LV_USE_MONKEY 0
#define LV_USE_GRIDNAV 0
#define LV_USE_FRAGMENT 0
#define LV_USE_IMGFONT 0

/* 观察者组件固件已启用，保持一致 */
#define LV_USE_OBSERVER 1

#define LV_USE_IME_PINYIN 0
#define LV_USE_FILE_EXPLORER 0
#define LV_USE_FONT_MANAGER 0
#define LV_USE_TEST 0
#define LV_USE_TRANSLATION 0
#define LV_USE_COLOR_FILTER     0

/*====================
 * 显示与输入设备驱动：预览器直接渲染到内存帧缓冲，全部关闭
 *====================*/

#define LV_USE_SDL              0
#define LV_USE_X11              0
#define LV_USE_WAYLAND          0
#define LV_USE_LINUX_FBDEV      0
#define LV_USE_NUTTX    0
#define LV_USE_LINUX_DRM        0
#define LV_USE_TFT_ESPI         0
#define LV_USE_LOVYAN_GFX         0
#define LV_USE_EVDEV    0
#define LV_USE_LIBINPUT    0
#define LV_USE_ST7735        0
#define LV_USE_ST7789        0
#define LV_USE_ST7796        0
#define LV_USE_ILI9341       0
#define LV_USE_FT81X         0
#define LV_USE_NV3007        0
#define LV_USE_GENERIC_MIPI 0
#define LV_USE_RENESAS_GLCDC    0
#define LV_USE_ST_LTDC    0
#define LV_USE_NXP_ELCDIF   0
#define LV_USE_WINDOWS    0
#define LV_USE_UEFI 0
#define LV_USE_OPENGLES   0
#define LV_USE_GLFW   0
#define LV_USE_QNX              0
#define LV_USE_EXT_DATA   0

/*====================
 * 示例与演示：构建脚本只编译 src 目录，这里一并关闭
 *====================*/

#define LV_BUILD_EXAMPLES 0
#define LV_BUILD_DEMOS 0

#endif /* LV_CONF_H */
