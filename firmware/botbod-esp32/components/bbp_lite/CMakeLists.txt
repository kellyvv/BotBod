# 将本仓纯 C99 零堆分配 libbbp_lite 协议核直接封装为 ESP-IDF 组件，全端共用一份源码
set(BBP_ROOT "${CMAKE_CURRENT_LIST_DIR}/../../../bbp-lite-4g")

idf_component_register(
    SRCS
        "${BBP_ROOT}/src/bbp_types.c"
        "${BBP_ROOT}/src/bbp_json.c"
        "${BBP_ROOT}/src/bbp_audio.c"
        "${BBP_ROOT}/src/bbp_queue.c"
        "${BBP_ROOT}/src/bbp_codec.c"
        "${BBP_ROOT}/src/bbp_client.c"
    INCLUDE_DIRS
        "${BBP_ROOT}/include"
)
