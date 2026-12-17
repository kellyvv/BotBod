# BotBod 纯自主串口配网核心与圆屏审批状态机组件（零第三方私有依赖）
idf_component_register(
    SRCS
        "src/botbod_mdns_core.c"
        "src/botbod_portal_core.c"
        "src/botbod_prov_core.c"
        "src/botbod_ui_core.c"
        "src/botbod_voice_session.c"
        "src/botbod_ws_reasm.c"
    INCLUDE_DIRS
        "include"
    REQUIRES
        bbp_lite
)
