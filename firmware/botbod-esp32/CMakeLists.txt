# BotBod 纯自主 ESP-IDF 6.0.3 原生固件工程（零外部私有子模块，直连 BBP-Lite/1.0）
cmake_minimum_required(VERSION 3.16)

# 读取自主固件版本号
if(EXISTS "${CMAKE_CURRENT_LIST_DIR}/version.txt")
    file(STRINGS "${CMAKE_CURRENT_LIST_DIR}/version.txt" _botbod_ver_lines LIMIT_COUNT 1)
    list(GET _botbod_ver_lines 0 PROJECT_VER)
    string(STRIP "${PROJECT_VER}" PROJECT_VER)
else()
    set(PROJECT_VER "0.3.0")
endif()

set(EXTRA_COMPONENT_DIRS
    "${CMAKE_CURRENT_LIST_DIR}/components"
)

include($ENV{IDF_PATH}/tools/cmake/project.cmake)
project(botbod-esp32)

# 向 LVGL 暴露自主 ESP32-S3 PIE 混合加速头文件，并将内置 O(1) TLSF 池直接建于八线 PSRAM（0 内部 DRAM 占用）
idf_component_get_property(_botbod_lvgl_lib lvgl__lvgl COMPONENT_LIB)
if(_botbod_lvgl_lib)
    target_include_directories(${_botbod_lvgl_lib} PRIVATE "${CMAKE_CURRENT_LIST_DIR}/main")
    target_compile_definitions(${_botbod_lvgl_lib} PRIVATE
        "LV_MEM_POOL_INCLUDE=\"botbod_lv_pool.h\""
        "LV_MEM_POOL_ALLOC=botbod_lv_psram_alloc"
    )
endif()

# 仅针对托管组件 espressif__esp_websocket_client 在阻塞握手期间临时释放外层 client->lock，
# 消除 FreeRTOS 优先级继承粘滞（prio=3 粘滞至 23 饿死核心 1 动画线程），不修改 managed_components/
idf_component_get_property(_botbod_ws_lib espressif__esp_websocket_client COMPONENT_LIB)
if(_botbod_ws_lib)
    target_compile_options(${_botbod_ws_lib} PRIVATE
        "SHELL:-include ${CMAKE_CURRENT_LIST_DIR}/main/botbod_ws_connect_guard.h"
    )
endif()
