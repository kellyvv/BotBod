# BotBod 自主超低功耗蓝牙挂件 Zephyr 应用构建脚本
# 完全独立构建，不依赖任何第三方私有蓝牙固件库。

cmake_minimum_required(VERSION 3.20.0)

find_package(Zephyr REQUIRED HINTS $ENV{ZEPHYR_BASE})
project(botbod_ble_pendant VERSION 1.0.0 LANGUAGES C)

target_include_directories(app PRIVATE ${CMAKE_CURRENT_LIST_DIR}/include)

target_sources(app PRIVATE
  ${CMAKE_CURRENT_LIST_DIR}/src/botbod_ble_proto.c
  ${CMAKE_CURRENT_LIST_DIR}/src/botbod_zephyr_app.c
  ${CMAKE_CURRENT_LIST_DIR}/src/main.c
)

target_compile_options(app PRIVATE
  -Wall
  -Wextra
  -Werror
  -Werror=incompatible-pointer-types
)
