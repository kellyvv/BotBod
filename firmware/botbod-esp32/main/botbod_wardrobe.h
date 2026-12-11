/*
 * Copyright (c) BotBod Contributors
 * BotBod 全身一体化 60 FPS 衣橱、无线安全热写 bb_media 与纯内存魔法变身转场引擎
 *
 * 设计要点：
 * - 彻底移除不贴合的 2D 挂件贴纸位图，全部服装均为原生 60 FPS 全身一体化 BBDV01 活体流；
 * - 无线换装安全红线：仅允许写入 bb_media (0xC20000, <=19 MiB)，严禁触碰 NVS [0x11000, 0x1D000)、
 *   引导分区或 App 分区；严格校验 BBDV01 魔数头、字节长度与整包 SHA-256；
 * - 变身仪式感：擦写期间冻结旧精灵帧进 PSRAM，全程纯内存运行 60 FPS 魔法星光/光带编织动画，
 *   写完校验通过触发星芒绽放 + 15 帧硬件双槽叠化平滑亮相；
 * - 仅保留极简可选的纯程序化氛围粒子（微雪/细雨/星光/樱花/气泡），零位图占用。
 * SPDX-License-Identifier: Apache-2.0
 */

#pragma once

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

#define BOTBOD_OUTFIT_ID_MAX          48u
#define BOTBOD_OUTFIT_NAME_MAX        64u
#define BOTBOD_OUTFIT_URL_MAX         384u
#define BOTBOD_OUTFIT_SHA256_HEX_LEN  64u
#define BOTBOD_WARDROBE_CATALOG_MAX   12u
#define BOTBOD_MEDIA_PART_ADDR        0xC20000u
#define BOTBOD_MEDIA_PART_MAX_BYTES   (19u * 1024u * 1024u)

/* 极简可选纯程序化 60 FPS 氛围粒子特效（零位图资源） */
typedef enum {
    BOTBOD_WD_FX_NONE = 0,
    BOTBOD_WD_FX_SNOW = 1,      /* 微雪 */
    BOTBOD_WD_FX_RAIN = 2,      /* 细雨 */
    BOTBOD_WD_FX_SPARKLES = 3,  /* 星光 */
    BOTBOD_WD_FX_SAKURA = 4,    /* 樱花 */
    BOTBOD_WD_FX_BUBBLES = 5,   /* 气泡 */
    BOTBOD_WD_FX_COUNT = 6,
} botbod_wd_effect_t;

/* 魔法星光变身转场阶段 */
typedef enum {
    BOTBOD_TRANSFORM_IDLE = 0,
    BOTBOD_TRANSFORM_WEAVING = 1, /* 正在无线下载与安全热写 bb_media（纯内存魔法编织） */
    BOTBOD_TRANSFORM_BURST = 2,   /* 校验通过，星芒绽放 + 15 帧硬件双槽叠化亮相 */
    BOTBOD_TRANSFORM_ERROR = 3,   /* 异常温和收尾 */
} botbod_transform_phase_t;

/* 当前衣橱整体状态（全身套装 + 可选氛围粒子） */
typedef struct {
    char outfit_id[BOTBOD_OUTFIT_ID_MAX];
    char outfit_name[BOTBOD_OUTFIT_NAME_MAX];
    uint8_t effect;
    bool auto_enabled;
    bool installing;
    uint8_t transform_phase;
    uint8_t progress_pct;
} botbod_wardrobe_state_t;

/* 从中枢同步到圆屏展示的单套全身服装条目 */
typedef struct {
    char id[BOTBOD_OUTFIT_ID_MAX];
    char name_zh[BOTBOD_OUTFIT_NAME_MAX];
    char name_en[BOTBOD_OUTFIT_NAME_MAX];
    uint32_t accent_hex;
    bool ready;
    bool is_custom;
} botbod_wardrobe_outfit_entry_t;

/* 无线安装全身套装请求参数 */
typedef struct {
    char outfit_id[BOTBOD_OUTFIT_ID_MAX];
    char outfit_name[BOTBOD_OUTFIT_NAME_MAX];
    char url[BOTBOD_OUTFIT_URL_MAX];
    char sha256_hex[BOTBOD_OUTFIT_SHA256_HEX_LEN + 1u];
    uint32_t size_bytes;
    int8_t effect_override; /* <0 表示不改当前粒子，>=0 表示联动切换氛围粒子 */
} botbod_outfit_install_req_t;

/* 保留兼容结构体声明（供 BBDV 解码器零侵入编译） */
typedef struct {
    bool valid;
    bool is_jolly;
    uint8_t clip_idx;
    uint16_t rel_frame;
    uint16_t clip_frames;
    bool blend_valid;
    uint8_t blend_clip_idx;
    uint16_t blend_rel_frame;
    uint16_t blend_clip_frames;
    uint8_t blend_w32;
} botbod_avatar_track_state_t;

/* 生命周期初始化（从 NVS 恢复已安装 outfit_id、名称与可选氛围粒子） */
void botbod_wardrobe_init(void);

/* 读写当前衣橱状态与已安装全身套装 ID */
void botbod_wardrobe_get_state(botbod_wardrobe_state_t *out);
const char *botbod_wardrobe_get_outfit_id(void);
const char *botbod_wardrobe_get_outfit_name(bool en);
void botbod_wardrobe_set_installed_outfit(const char *outfit_id,
                                          const char *outfit_name,
                                          bool persist);
bool botbod_wardrobe_set_effect(uint8_t effect_id, bool persist, bool animate);
bool botbod_wardrobe_apply_effect_str(const char *effect_str, bool clear_all,
                                      bool persist, bool animate);
void botbod_wardrobe_cycle_effect(bool persist);
void botbod_wardrobe_clear(bool persist, bool animate);

/* 中枢衣橱目录与 AI 定制状态同步（供微雪圆屏「设置 -> 个性化 -> 衣橱穿搭」渲染） */
void botbod_wardrobe_sync_catalog(const botbod_wardrobe_outfit_entry_t *entries,
                                  size_t count,
                                  const char *custom_status_zh,
                                  const char *custom_status_en,
                                  bool auto_enabled);
size_t botbod_wardrobe_get_catalog_count(void);
bool botbod_wardrobe_get_catalog_entry(size_t idx, botbod_wardrobe_outfit_entry_t *out);
void botbod_wardrobe_get_custom_status(char *out, size_t cap, bool en);
bool botbod_wardrobe_get_auto_enabled(void);
void botbod_wardrobe_set_auto_enabled(bool enabled, bool persist);
uint32_t botbod_wardrobe_get_catalog_rev(void);

/* 无线安全热写 bb_media 全身换装入口（立即返回，后台内部 DRAM 栈任务流式下载校验与刷写） */
bool botbod_wardrobe_validate_install_req(const botbod_outfit_install_req_t *req,
                                          char *err_buf, size_t err_cap);
bool botbod_wardrobe_validate_media_partition(const char *label,
                                              uint32_t address,
                                              uint32_t size_bytes);
bool botbod_wardrobe_start_install(const botbod_outfit_install_req_t *req,
                                   char *err_buf, size_t err_cap);
bool botbod_wardrobe_is_installing(void);

/* 魔法星光变身转场控制（可供真机安装任务、压测或 ui_sim 仿真器驱动） */
void botbod_wardrobe_transform_begin(const char *target_outfit_name, uint64_t now_ms);
void botbod_wardrobe_transform_set_progress(uint8_t pct, uint64_t now_ms);
void botbod_wardrobe_transform_trigger_burst(uint64_t now_ms);
void botbod_wardrobe_transform_fail(uint64_t now_ms);
void botbod_wardrobe_transform_reset(void);
botbod_transform_phase_t botbod_wardrobe_get_transform_phase(void);
uint8_t botbod_wardrobe_get_transform_progress(void);

/* 压测临时场景接管/恢复（循环演示 60 FPS 纯内存魔法星光变身 + 微雪粒子，不污染 NVS） */
void botbod_wardrobe_set_bench_override(bool active);

/* 粒子枚举名称解析与文案 */
const char *botbod_wardrobe_effect_slug(uint8_t id);
const char *botbod_wardrobe_effect_label(uint8_t id, bool en);
bool botbod_wardrobe_parse_effect(const char *s, uint8_t *out_id);

/* 格式化摘要（供设置页副标题）与 JSON（供 BBP-Lite / 串口响应） */
void botbod_wardrobe_format_summary(char *out, size_t cap, bool en);
void botbod_wardrobe_format_json(char *out, size_t cap);

/* 每帧步进状态机与纯内存 60 FPS 条带叠加渲染（零 Flash 访问、零堆分配） */
bool botbod_wardrobe_tick(uint64_t now_ms);
bool botbod_wardrobe_has_active_layers(void);
bool botbod_wardrobe_has_active_effect(void);
bool botbod_wardrobe_has_pending_dirty(void);
bool botbod_wardrobe_is_animating(void);
bool botbod_wardrobe_prepare_frame(int32_t avatar_shift_y, uint64_t now_ms);
bool botbod_wardrobe_get_dirty_y_bounds(int32_t avatar_shift_y,
                                        int32_t *out_y0, int32_t *out_y1);
bool botbod_wardrobe_stripe_needs_overlay(int32_t y0, int32_t y1);
void botbod_wardrobe_overlay_stripe(uint16_t *dst_stripe, int32_t w,
                                    int32_t y0, int32_t y1);
uint32_t botbod_wardrobe_estimate_frame_us(void);

/* 流式 SHA-256 纯 C 校验器（供热写 bb_media 与主机 C11 单测共享） */
typedef struct {
    uint32_t state[8];
    uint64_t bitlen;
    uint8_t data[64];
    size_t datalen;
} botbod_wd_sha256_t;

void botbod_wd_sha256_init(botbod_wd_sha256_t *ctx);
void botbod_wd_sha256_update(botbod_wd_sha256_t *ctx, const uint8_t *buf, size_t len);
void botbod_wd_sha256_final_hex(botbod_wd_sha256_t *ctx, char out_hex[65]);

/* 串口调试命令：>wardrobe / >wardrobe effect=... / >wardrobe transform_demo / >wardrobe install ... */
bool botbod_wardrobe_handle_serial_cmd(const char *line, char *reply_buf, size_t reply_cap);

#ifdef __cplusplus
}
#endif
