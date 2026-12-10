cmake_minimum_required(VERSION 3.16)
project(bbp_lite_4g C)

set(CMAKE_C_STANDARD 99)
set(CMAKE_C_STANDARD_REQUIRED ON)
set(CMAKE_C_EXTENSIONS OFF)

option(BBP_ENABLE_SANITIZERS "启用 AddressSanitizer 与 UndefinedBehaviorSanitizer" OFF)

add_library(bbp_lite STATIC
    src/bbp_types.c
    src/bbp_audio.c
    src/bbp_json.c
    src/bbp_codec.c
    src/bbp_queue.c
    src/bbp_client.c
)

target_include_directories(bbp_lite
    PUBLIC
        ${CMAKE_CURRENT_SOURCE_DIR}/include
)

target_compile_options(bbp_lite
    PRIVATE
        -Wall
        -Wextra
        -Werror
        -pedantic
)

add_executable(bbp_cli
    src/bbp_cli.c
)

target_link_libraries(bbp_cli PRIVATE bbp_lite)
target_compile_options(bbp_cli PRIVATE -Wall -Wextra -Werror -pedantic)

add_executable(test_bbp_lite
    tests/test_bbp_lite.c
)

target_link_libraries(test_bbp_lite PRIVATE bbp_lite)
target_compile_options(test_bbp_lite PRIVATE -Wall -Wextra -Werror -pedantic)

if(BBP_ENABLE_SANITIZERS)
    foreach(target_name IN ITEMS bbp_lite bbp_cli test_bbp_lite)
        target_compile_options(${target_name} PRIVATE -g -O1 -fsanitize=address,undefined -fno-omit-frame-pointer)
        target_link_options(${target_name} PRIVATE -fsanitize=address,undefined)
    endforeach()
endif()

include(CTest)
if(BUILD_TESTING)
    add_test(NAME bbp_lite_unit_tests COMMAND test_bbp_lite)
    add_test(NAME bbp_lite_cli_primitives COMMAND bbp_cli emit-all-primitives)
    add_test(NAME bbp_lite_cli_offline COMMAND bbp_cli simulate-offline --capacity 3 --push 5)
endif()
