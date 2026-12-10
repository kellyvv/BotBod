# BotBod 纯自主视网膜超清热区引擎（BBHD01）、466P 3D 差分流解码器（BBDV01）与轻量像素解码器（BBPIX01）组件
idf_component_register(
    SRCS
        "src/botbod_bbhd_engine.c"
        "src/botbod_bbdv.c"
        "src/botbod_bbpix.c"
        "src/botbod_life_director.c"
    INCLUDE_DIRS
        "include"
    EMBED_FILES
        "../../../assets/dist/botbod_idle.bbpix"
        "../../../assets/dist/starling_fluff_466_jpg.bbhd"
)
