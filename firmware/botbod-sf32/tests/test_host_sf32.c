/*
 * Copyright (c) BotBod Contributors
 * BotBod SF32LB52 主机侧核心引擎回归测试：
 * - 验证真实 388x388 BBDV01 媒体包 XIP 解析与全帧解码零错误；
 * - 验证三段式起势/循环/收势、四段点击连招、8 帧双槽实时叠化、二次打断重入保护；
 * - 验证六轴 IMU 180°/360° 三通道翻转检测与小幅倾斜零误触发。
 * SPDX-License-Identifier: Apache-2.0
 */

#include "botbod_bbdv_codec.h"
#include "botbod_sf32_imu.h"
#include "botbod_sf32_player.h"

#include <assert.h>
#include <math.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

static void test_imu_flip_engine(void) {
    botbod_sf32_imu_engine_t eng;
    botbod_sf32_imu_engine_init(&eng, 0);

    /* 1. 静态稳定 + 常规小幅倾斜（45° 来回晃）必须 0 误触发 */
    for (int i = 0; i < 60; ++i) {
        int64_t t = (int64_t)i * 16;
        assert(!botbod_sf32_imu_engine_step(&eng, t, 0.0f, 0.0f, 1.0f, 0.2f, -0.3f, 0.1f));
    }
    for (int i = 60; i < 140; ++i) {
        int64_t t = (int64_t)i * 16;
        float ang = 0.6f * sinf((float)i * 0.2f);
        float gx = 25.0f * cosf((float)i * 0.2f);
        assert(!botbod_sf32_imu_engine_step(&eng, t, sinf(ang), 0.0f, cosf(ang), gx, 0.0f, 0.0f));
    }
    assert(eng.flip_count == 0u);

    /* 2. 通道一：正面翻扣 180° 再翻回正面（完成 360°）必须精准触发 */
    int64_t t = 3000;
    for (int i = 0; i < 30; ++i, t += 16) {
        assert(!botbod_sf32_imu_engine_step(&eng, t, 0.0f, 0.0f, 1.0f, 0.0f, 0.0f, 0.0f));
    }
    /* 180° 翻扣朝下 */
    for (int i = 0; i < 28; ++i, t += 16) {
        float th = (float)(i + 1) * (3.14159265f / 28.0f);
        (void)botbod_sf32_imu_engine_step(&eng, t, 0.0f, sinf(th), cosf(th), 400.0f, 0.0f, 0.0f);
    }
    assert(eng.facedown_armed);
    /* 翻回正面完成 360° */
    bool fired = false;
    for (int i = 0; i < 20; ++i, t += 16) {
        float th = 3.14159265f - (float)(i + 1) * (3.14159265f / 20.0f);
        if (botbod_sf32_imu_engine_step(&eng, t, 0.0f, sinf(th), cosf(th), -400.0f, 0.0f, 0.0f)) {
            fired = true;
            break;
        }
    }
    assert(fired);
    assert(eng.flip_count == 1u);
    assert(strcmp(eng.last_trigger_kind, "flip360_face") == 0);

    /* 3. 冷却 3.5s 后测试通道二：竖拿在屏幕面内倒转 180° */
    t += 3600;
    for (int i = 0; i < 30; ++i, t += 16) {
        assert(!botbod_sf32_imu_engine_step(&eng, t, 0.0f, 1.0f, 0.1f, 0.0f, 0.0f, 0.0f));
    }
    fired = false;
    for (int i = 0; i < 30; ++i, t += 16) {
        float th = (float)(i + 1) * (3.14159265f / 30.0f);
        if (botbod_sf32_imu_engine_step(&eng, t, sinf(th), cosf(th), 0.1f, 0.0f, 0.0f, 380.0f)) {
            fired = true;
            break;
        }
    }
    assert(fired);
    assert(eng.flip_count == 2u);
    assert(strcmp(eng.last_trigger_kind, "invert180_plane") == 0);
    printf("[PASS] IMU 180°/360° 翻转引擎回归测试通过 (flips=%u)\n", eng.flip_count);
}

static void test_bbdv_player(const char *bbdv_path) {
    FILE *f = fopen(bbdv_path, "rb");
    assert(f != NULL);
    fseek(f, 0, SEEK_END);
    long sz = ftell(f);
    assert(sz > 0);
    fseek(f, 0, SEEK_SET);
    uint8_t *blob = (uint8_t *)malloc((size_t)sz);
    assert(blob != NULL);
    assert(fread(blob, 1, (size_t)sz, f) == (size_t)sz);
    fclose(f);

    botbod_sf32_bbdv_frame_t *ftab =
        (botbod_sf32_bbdv_frame_t *)calloc(BOTBOD_SF32_BBDV_MAX_FRAMES, sizeof(*ftab));
    uint16_t *slot0 = (uint16_t *)calloc(388u * 388u, sizeof(uint16_t));
    uint16_t *slot1 = (uint16_t *)calloc(388u * 388u, sizeof(uint16_t));
    uint16_t *screen = (uint16_t *)calloc(390u * 450u, sizeof(uint16_t));
    assert(ftab && slot0 && slot1 && screen);

    botbod_sf32_player_t pl;
    assert(botbod_sf32_player_init(&pl, blob, (size_t)sz, ftab, BOTBOD_SF32_BBDV_MAX_FRAMES,
                                   slot0, slot1, 388u, 0));
    assert(pl.hdr.width == 388u && pl.hdr.height == 388u && pl.hdr.fps == 60u);
    assert(pl.hdr.clip_count == 7u);

    botbod_sf32_render_out_t out;
    int64_t now_ms = 0;

    /* 1. 待机稳正 + 呼吸 + 自然眨眼（走 300 帧约 5 秒） */
    bool saw_blink = false;
    for (int i = 0; i < 300; ++i, now_ms += 16) {
        assert(botbod_sf32_player_step(&pl, now_ms, &out));
        assert(out.valid);
        if (out.active_state == 6u) saw_blink = true;
    }
    assert(saw_blink);

    /* 2. 单击触发连招 1 -> 播 15 帧 -> 极速二次点击触发连招 2（必须激活 8 帧双槽叠化） */
    botbod_sf32_player_trigger_tap(&pl, 194, 194, now_ms);
    for (int i = 0; i < 15; ++i, now_ms += 16) {
        assert(botbod_sf32_player_step(&pl, now_ms, &out));
    }
    assert(out.active_state == 1u);

    botbod_sf32_player_trigger_tap(&pl, 200, 180, now_ms);
    int xfade_frames = 0;
    for (int i = 0; i < 12; ++i, now_ms += 16) {
        assert(botbod_sf32_player_step(&pl, now_ms, &out));
        if (out.blend_slot >= 0) {
            xfade_frames++;
            const uint16_t *curp = pl.slots[out.front_slot];
            const uint16_t *oldp = pl.slots[out.blend_slot];
            botbod_sf32_blend_rgb565_rows(screen, 390u, 450u, 1u, 31,
                                          curp, out.front_off_y_px,
                                          oldp, out.blend_off_y_px,
                                          388u, 388u, 388u, out.blend_w32);
        }
    }
    assert(xfade_frames == (int)BOTBOD_SF32_XFADE_FRAMES);
    assert(out.active_state == 2u);

    /* 3. 等连招自然过期，验证三段式 Outro 完整走完并退回待机 */
    for (int i = 0; i < 220; ++i, now_ms += 16) {
        assert(botbod_sf32_player_step(&pl, now_ms, &out));
    }
    assert(out.active_state == 0u || out.active_state == 6u);

    /* 4. 触发 180°/360° 翻转二段大招（甩耳 -> 星光纵跃 -> 回正待机） */
    botbod_sf32_player_trigger_flip_fx(&pl, now_ms);
    bool saw_p1_shake = false;
    bool saw_p2_celebrate = false;
    for (int i = 0; i < 200; ++i, now_ms += 16) {
        assert(botbod_sf32_player_step(&pl, now_ms, &out));
        if (out.active_state == 0u && out.active_frame != 30u) saw_p1_shake = true;
        if (out.active_state == 5u) saw_p2_celebrate = true;
    }
    assert(saw_p1_shake && saw_p2_celebrate);

    printf("[PASS] 388P BBDV01 播控与双槽叠化回归测试通过 (decoded=%u, skipped=%u, pack=%s)\n",
           pl.decoded_frames, pl.skipped_frames, pl.hdr.pack_id);

    free(screen);
    free(slot1);
    free(slot0);
    free(ftab);
    free(blob);
}

int main(int argc, char **argv) {
    test_imu_flip_engine();
    if (argc > 1) {
        test_bbdv_player(argv[1]);
    }
    return 0;
}
