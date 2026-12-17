/*
 * Copyright (c) BotBod Contributors
 * BotBod 纯自主 ESP32 原生组件主机侧 C11 单元测试桩（支持 ASan/UBSan 与多线程验证）
 * 实盘验证 BBHD01、BBPIX01、五大串口调参、嵌套 @status、botbod_device_id 闭环、avatar.motion 与审批状态机
 * SPDX-License-Identifier: Apache-2.0
 */

#include "botbod_bbhd_engine.h"
#include "botbod_bbpix.h"
#include "botbod_core.h"

#include <assert.h>
#include <pthread.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

typedef struct {
    char key[32];
    char val[300];
    bool used;
} kv_slot_t;

static kv_slot_t s_nvs[32];
static bool s_wifi_ok = false;
static bool s_ws_ok = false;
static bool s_prov_ok = false;
static int s_mint_status = 200;
static int s_brightness = 80;
static int s_sleep = 300;
static int s_volume = 75;
static bool s_speaker = true;
static int s_mic_gain = 24;
static bool s_dnd = false;
static char s_lang[8] = "zh";
static char s_avatar_pack[32] = "starling-fluff";
static char s_device_id[128] = "bb-175c-test01";
static char s_last_mint_did[128] = "";
static char s_last_mint_hub[256] = "";
static char s_last_wifi_ssid[64] = "";
static char s_last_wifi_pass[128] = "";
static char s_stub_mdns_url[256] = "";
static bool s_stub_softap_active = false;
static int s_kicks = 0;
static int s_restarts = 0;
static int s_nvs_set_calls = 0;
static bool s_stub_reject_3d = false;
static bool s_stub_reject_lang = false;

static bool stub_nvs_get(const char *k, char *out, size_t cap) {
    for (int i = 0; i < 32; ++i) {
        if (s_nvs[i].used && strcmp(s_nvs[i].key, k) == 0) {
            strncpy(out, s_nvs[i].val, cap - 1u);
            out[cap - 1u] = '\0';
            return true;
        }
    }
    return false;
}

static bool stub_nvs_set(const char *k, const char *v) {
    s_nvs_set_calls++;
    for (int i = 0; i < 32; ++i) {
        if (s_nvs[i].used && strcmp(s_nvs[i].key, k) == 0) {
            strncpy(s_nvs[i].val, v, sizeof(s_nvs[i].val) - 1u);
            s_nvs[i].val[sizeof(s_nvs[i].val) - 1u] = '\0';
            return true;
        }
    }
    for (int i = 0; i < 32; ++i) {
        if (!s_nvs[i].used) {
            s_nvs[i].used = true;
            strncpy(s_nvs[i].key, k, sizeof(s_nvs[i].key) - 1u);
            strncpy(s_nvs[i].val, v, sizeof(s_nvs[i].val) - 1u);
            return true;
        }
    }
    return false;
}

static bool stub_nvs_erase(const char *k) {
    for (int i = 0; i < 32; ++i) {
        if (s_nvs[i].used && strcmp(s_nvs[i].key, k) == 0) {
            s_nvs[i].used = false;
        }
    }
    return true;
}

static bool stub_is_prov(void) { return s_prov_ok; }
static bool stub_clear_pair(void) { s_prov_ok = false; return true; }
static bool stub_set_pair(const char *a, const char *r, int64_t e) {
    (void)e;
    s_prov_ok = (a && a[0] && r && r[0]);
    return s_prov_ok;
}
static void stub_apply_wifi(const char *s, const char *p) {
    snprintf(s_last_wifi_ssid, sizeof(s_last_wifi_ssid), "%s", s ? s : "");
    snprintf(s_last_wifi_pass, sizeof(s_last_wifi_pass), "%s", p ? p : "");
    s_wifi_ok = true;
}
static bool stub_wifi_ok(void) { return s_wifi_ok; }
static bool stub_ws_ok(void) { return s_ws_ok; }
static const char *stub_nid(void) { return s_device_id; }
static bool stub_did_set(const char *did) {
    snprintf(s_device_id, sizeof(s_device_id), "%s", did);
    return true;
}
static const char *stub_ver(void) { return "0.3.0"; }
static const char *stub_bid(void) { return "botbod-waveshare-s3-175c"; }
static int stub_mint(const char *hub, const char *sdk, const char *did,
                     char *oa, size_t ac, char *or_, size_t rc, int64_t *oe) {
    (void)sdk;
    snprintf(s_last_mint_hub, sizeof(s_last_mint_hub), "%s", hub ? hub : "");
    snprintf(s_last_mint_did, sizeof(s_last_mint_did), "%s", did ? did : "");
    if (s_mint_status == 200) {
        strncpy(oa, "bbdt_test_access_0123456789abcdef", ac - 1u);
        strncpy(or_, "bbrt_test_refresh_0123456789abcdef", rc - 1u);
        if (oe) *oe = 3600;
    }
    return s_mint_status;
}
static bool stub_discover_mdns(char *out_url, size_t cap) {
    if (s_stub_mdns_url[0] == '\0') {
        return false;
    }
    snprintf(out_url, cap, "%s", s_stub_mdns_url);
    return true;
}
static bool stub_softap_start(void) {
    s_stub_softap_active = true;
    return true;
}
static void stub_softap_stop(void) {
    s_stub_softap_active = false;
}
static bool stub_softap_active(void) {
    return s_stub_softap_active;
}
static void stub_restart(void) { s_restarts++; }
static void stub_kick(void) { s_kicks++; }
static void stub_br_set(int pct) { s_brightness = pct; }
static int stub_br_get(void) { return s_brightness; }
static void stub_slp_set(int sec) { s_sleep = sec; }
static int stub_slp_get(void) { return s_sleep; }
static void stub_vol_set(int pct) { s_volume = pct; }
static int stub_vol_get(void) { return s_volume; }
static void stub_spk_set(bool on) { s_speaker = on; }
static bool stub_spk_get(void) { return s_speaker; }
static void stub_mg_set(int db) { s_mic_gain = db; }
static int stub_mg_get(void) { return s_mic_gain; }
static bool stub_av_set(const char *p) {
    if (s_stub_reject_3d && p && strcmp(p, "bod-capsule-3d") == 0) {
        return false;
    }
    snprintf(s_avatar_pack, sizeof(s_avatar_pack), "%s", p);
    return true;
}
static const char *stub_av_get(void) { return s_avatar_pack; }
static bool stub_av_hd(void) { return true; }
static void stub_dnd_set(bool on) { s_dnd = on; }
static bool stub_dnd_get(void) { return s_dnd; }
static bool stub_lang_set(const char *lang) {
    if (s_stub_reject_lang) {
        return false;
    }
    snprintf(s_lang, sizeof(s_lang), "%s", lang ? lang : "zh");
    return true;
}
static const char *stub_lang_get(void) { return s_lang; }

static const botbod_prov_ops_t k_stub_ops = {
    .nvs_get_str = stub_nvs_get,
    .nvs_set_str = stub_nvs_set,
    .nvs_erase_key = stub_nvs_erase,
    .is_provisioned = stub_is_prov,
    .clear_pairing = stub_clear_pair,
    .set_token_pair = stub_set_pair,
    .apply_wifi = stub_apply_wifi,
    .wifi_is_connected = stub_wifi_ok,
    .ws_is_connected = stub_ws_ok,
    .node_id = stub_nid,
    .on_device_id_set = stub_did_set,
    .firmware_version = stub_ver,
    .board_id = stub_bid,
    .mint_device_token = stub_mint,
    .request_restart = stub_restart,
    .kick_activate = stub_kick,
    .on_brightness_set = stub_br_set,
    .on_brightness_get = stub_br_get,
    .on_sleep_set = stub_slp_set,
    .on_sleep_get = stub_slp_get,
    .on_volume_set = stub_vol_set,
    .on_volume_get = stub_vol_get,
    .on_speaker_set = stub_spk_set,
    .on_speaker_get = stub_spk_get,
    .on_mic_gain_set = stub_mg_set,
    .on_mic_gain_get = stub_mg_get,
    .on_avatar_pack_set = stub_av_set,
    .on_avatar_pack_get = stub_av_get,
    .on_avatar_hd_ready = stub_av_hd,
    .on_dnd_set = stub_dnd_set,
    .on_dnd_get = stub_dnd_get,
    .on_lang_set = stub_lang_set,
    .on_lang_get = stub_lang_get,
    .discover_hub_mdns = stub_discover_mdns,
    .start_softap_portal = stub_softap_start,
    .stop_softap_portal = stub_softap_stop,
    .is_softap_active = stub_softap_active,
};

static bool stub_bbhd_decode(const uint8_t *webp_data, size_t webp_bytes,
                             uint16_t expected_w, uint16_t expected_h,
                             uint16_t **out_rgb565, void *user_ctx) {
    (void)webp_data;
    (void)webp_bytes;
    (void)user_ctx;
    size_t px = (size_t)expected_w * (size_t)expected_h;
    uint16_t *buf = (uint16_t *)calloc(px, sizeof(uint16_t));
    if (!buf) return false;
    /* 填入暗蓝底色便于检验程序化星芒/光弧/金环粒子叠画像素变化 */
    for (size_t i = 0; i < px; ++i) {
        buf[i] = 0x0021u;
    }
    *out_rgb565 = buf;
    return true;
}

static void stub_bbhd_free(uint16_t *buf, void *user_ctx) {
    (void)user_ctx;
    free(buf);
}

/* 确定性稀疏差异图解码桩（差异要么 0 要么 >=8 阶色差，且含 1~2px 相等间隙，用于逐像素等价性铁证） */
static bool stub_bbhd_decode_sparse_test(const uint8_t *webp_data, size_t webp_bytes,
                                         uint16_t expected_w, uint16_t expected_h,
                                         uint16_t **out_rgb565, void *user_ctx) {
    (void)user_ctx;
    size_t px = (size_t)expected_w * (size_t)expected_h;
    uint16_t *buf = (uint16_t *)calloc(px, sizeof(uint16_t));
    if (!buf) return false;
    uint32_t seed = (uint32_t)webp_bytes ^ ((uint32_t)webp_data[0] << 8) ^
                    ((uint32_t)webp_data[webp_bytes - 1u] << 16);
    if (expected_w == 466u && expected_h == 466u) {
        /* 基准底图：确定性渐变色，且 BASE_WAKING 与 BASE_MASTER 明显区分 */
        uint16_t base_bias = (seed & 1u) ? 0x1042u : 0x0821u;
        for (uint16_t y = 0u; y < expected_h; ++y) {
            for (uint16_t x = 0u; x < expected_w; ++x) {
                uint16_t r = (uint16_t)(((x >> 4) + (y >> 5)) & 15u);
                uint16_t g = (uint16_t)(((x >> 3) + (y >> 4)) & 31u);
                uint16_t b = (uint16_t)(((x >> 4) ^ (y >> 4)) & 15u);
                buf[(size_t)y * expected_w + x] = (uint16_t)(((r << 11) | (g << 5) | b) ^ base_bias);
            }
        }
    } else {
        /* 局部热区：默认继承统一基准占位，核心 22% 区域填入高对比像素并夹杂 1~2 像素相等间隙 */
        const uint16_t *base_ref = (const uint16_t *)user_ctx;
        uint16_t ox = (uint16_t)((466u - expected_w) / 2u);
        uint16_t oy = (uint16_t)((466u - expected_h) / 2u);
        for (uint16_t ry = 0u; ry < expected_h; ++ry) {
            for (uint16_t rx = 0u; rx < expected_w; ++rx) {
                uint16_t bpx = base_ref ? base_ref[(size_t)(oy + ry) * 466u + (ox + rx)] : 0x0821u;
                bool in_core = (rx >= expected_w / 4u && rx < (expected_w * 3u) / 4u &&
                                ry >= expected_h / 4u && ry < (expected_h * 3u) / 4u);
                bool gap = (((rx + ry) % 7u) == 0u) || (((rx + ry) % 7u) == 1u);
                if (in_core && !gap) {
                    buf[(size_t)ry * expected_w + rx] = (uint16_t)(bpx ^ (0xC618u ^ (uint16_t)(seed & 0x39E7u)));
                } else {
                    buf[(size_t)ry * expected_w + rx] = bpx;
                }
            }
        }
    }
    *out_rgb565 = buf;
    return true;
}

static uint8_t *read_whole_file(const char *path, size_t *out_len) {
    FILE *fp = fopen(path, "rb");
    assert(fp != NULL);
    fseek(fp, 0, SEEK_END);
    long sz = ftell(fp);
    assert(sz > 0);
    fseek(fp, 0, SEEK_SET);
    uint8_t *buf = (uint8_t *)malloc((size_t)sz);
    assert(buf != NULL);
    assert(fread(buf, 1, (size_t)sz, fp) == (size_t)sz);
    fclose(fp);
    *out_len = (size_t)sz;
    return buf;
}

static void *concurrent_worker(void *arg) {
    int id = *(int *)arg;
    char reply[BOTBOD_SERIAL_REPLY_MAX];
    for (int i = 0; i < 60; ++i) {
        assert(botbod_serial_handle_line(">status", reply, sizeof(reply)));
        assert(strstr(reply, "\"device\":{") != NULL);
        char cmd[64];
        snprintf(cmd, sizeof(cmd), ">brightness=%d", 20 + ((id * 7 + i) % 80));
        assert(botbod_serial_handle_line(cmd, reply, sizeof(reply)));
        assert(strstr(reply, "-> ok") != NULL);
        botbod_ui_snapshot_t snap;
        botbod_ui_get_snapshot(&snap);
        assert(snap.active_bot_id[0] != '\0');
    }
    return NULL;
}

int main(int argc, char **argv) {
    assert(argc >= 3);
    const char *bbpix_path = argv[1];
    const char *bbhd_path = argv[2];
    const char *bbhd_jpg_path = (argc >= 4) ? argv[3] : NULL;
    const char *mdns_pkt_path = (argc >= 5) ? argv[4] : NULL;

    /* 1. 验证 BBPIX01 自主像素资产解析与 466x466 渲染 */
    size_t bbpix_sz = 0;
    uint8_t *bbpix_raw = read_whole_file(bbpix_path, &bbpix_sz);
    botbod_bbpix_pack_t bbpix;
    assert(botbod_bbpix_parse(bbpix_raw, bbpix_sz, &bbpix));
    assert(bbpix.width == 64 && bbpix.height == 64);
    uint16_t *fb = (uint16_t *)calloc(466u * 466u, sizeof(uint16_t));
    assert(fb != NULL);
    botbod_bbpix_render_rgb565(&bbpix, fb, 466u, 466u, 0x0842u, 1200u, 0u);
    bool has_drawn = false;
    for (size_t i = 0; i < 466u * 466u; ++i) {
        if (fb[i] != 0x0842u) { has_drawn = true; break; }
    }
    assert(has_drawn);

    /* 1b. 验证像素风真 60 FPS 扩展引擎：亚像素连续呼吸、多心情微动效、星光与触控涟漪 */
    int pix_q8_min = 99999, pix_q8_max = -99999;
    int pix_distinct_q8 = 0;
    int pix_last_q8 = 0x7FFFFFFF;
    for (uint32_t f = 0; f < 90u; ++f) {
        botbod_bbpix_interact_t pi = {
            .audio_level = (f % 30u < 15u) ? 0.65f : 0.1f,
            .tap_active = (f >= 30u && f < 55u),
            .tap_x = 220u,
            .tap_y = 210u,
            .tap_age_ms = (f >= 30u) ? (f - 30u) * 17u : 10000u,
            .combo_stage = (f >= 60u) ? 3u : 0u,
            .combo_age_ms = (f >= 60u) ? (f - 60u) * 17u : 10000u,
        };
        int q8 = 0;
        botbod_bbpix_render_rgb565_ex(&bbpix, fb, 466u, 466u, 0x0000u, f * 17u,
                                      (uint8_t)(f / 15u), &pi, &q8);
        if (q8 < pix_q8_min) pix_q8_min = q8;
        if (q8 > pix_q8_max) pix_q8_max = q8;
        if (q8 != pix_last_q8) {
            pix_distinct_q8++;
            pix_last_q8 = q8;
        }
    }
    assert(pix_q8_max - pix_q8_min >= 512);
    assert(pix_distinct_q8 >= 40);
    free(fb);
    free(bbpix_raw);

    /* 2. 验证 BBHD01（WebP 原版 + 可选固件内嵌 JPEG 版）头部、双 CRC32 与 60 FPS 互动特效引擎 */
    const int bbhd_count = (bbhd_jpg_path != NULL) ? 2 : 1;
    for (int k = 0; k < bbhd_count; ++k) {
        size_t sz = 0;
        uint8_t *raw = read_whole_file(k == 0 ? bbhd_path : bbhd_jpg_path, &sz);
        botbod_bbhd_pack_t bbhd;
        assert(botbod_bbhd_parse_pack(raw, sz, &bbhd));
        assert(bbhd.width == 466 && bbhd.height == 466 && bbhd.layer_count == 13);
        if (k == 0) {
            botbod_bbhd_engine_t eng;
            botbod_bbhd_surface_state_t surf;
            memset(&eng, 0, sizeof(eng));
            memset(&surf, 0, sizeof(surf));
            assert(botbod_bbhd_engine_load(&eng, &bbhd, stub_bbhd_decode, stub_bbhd_free, NULL));
            botbod_bbhd_surface_reset(&surf, 466u, 466u, 60u);
            uint16_t *canvas = (uint16_t *)calloc(466u * 466u, sizeof(uint16_t));
            assert(canvas != NULL);

            /* 2a. 验证指尖点按星芒粒子涟漪 + 四段连招金色魔法星环与弹跳 offset_y */
            botbod_bbhd_pose_t pose = {
                .state = BOTBOD_BBHD_STATE_IDLE,
                .time_ms = 1200u,
                .state_ms = 1200u,
                .audio_level = 0.0f,
                .speaking_live = false,
                .happy = 0.8f,
            };
            botbod_bbhd_interact_t inter = {
                .tap_active = true,
                .tap_x = 160u,
                .tap_y = 180u,
                .tap_age_ms = 120u,
                .combo_stage = 3u,
                .combo_age_ms = 480u,
            };
            int off_y = 0;
            assert(botbod_bbhd_engine_render_frame_ex(&eng, &surf, canvas, &pose, &inter, &off_y));
            assert(off_y <= -5);
            bool found_tap_fx = false;
            for (int y = 130; y <= 230 && !found_tap_fx; ++y) {
                for (int x = 110; x <= 210; ++x) {
                    if (canvas[(size_t)y * 466u + (size_t)x] != 0x0021u) {
                        found_tap_fx = true;
                        break;
                    }
                }
            }
            assert(found_tap_fx);

            /* 2b. 验证第 4 段连招双层金色魔法星环爆发与说话态声波光弧（零越界） */
            inter.combo_stage = 4u;
            inter.combo_age_ms = 260u;
            pose.state = BOTBOD_BBHD_STATE_SPEAKING;
            pose.time_ms = 1400u;
            pose.audio_level = 0.82f;
            pose.speaking_live = true;
            assert(botbod_bbhd_engine_render_frame_ex(&eng, &surf, canvas, &pose, &inter, &off_y));
            assert(surf.fx_dirty.valid);

            /* 2c. 验证倾听态声波光弧与 60 FPS 亚像素连续呼吸 + 连续微笑/眨眼无阶梯插值 */
            inter.tap_active = false;
            inter.combo_stage = 0u;
            int q8_min = 99999, q8_max = -99999;
            int distinct_q8 = 0;
            int distinct_sig = 0;
            int prev_q8 = 0x7FFFFFFF;
            uint32_t prev_sig = 0xFFFFFFFFu;
            for (uint32_t f = 0; f < 120u; ++f) {
                botbod_bbhd_pose_t p60 = {
                    .state = BOTBOD_BBHD_STATE_IDLE,
                    .time_ms = f * 17u,
                    .state_ms = f * 17u,
                    .audio_level = 0.0f,
                    .speaking_live = false,
                    .happy = 0.0f,
                };
                int q8 = 0;
                assert(botbod_bbhd_engine_render_frame_q8(&eng, &surf, canvas, &p60, &inter, &q8));
                if (q8 < q8_min) q8_min = q8;
                if (q8 > q8_max) q8_max = q8;
                if (q8 != prev_q8) {
                    distinct_q8++;
                    prev_q8 = q8;
                }
                if (surf.face_sig != prev_sig) {
                    distinct_sig++;
                    prev_sig = surf.face_sig;
                }
            }
            assert(q8_max - q8_min >= 512);
            assert(distinct_q8 >= 60);
            assert(distinct_sig >= 18); /* 取消 6 阶微笑量化后 2 秒内至少应有 18 次以上连续表情阶跃 */

            pose.state = BOTBOD_BBHD_STATE_WAKING;
            pose.time_ms = 1600u;
            pose.audio_level = 0.65f;
            assert(botbod_bbhd_engine_render_frame_ex(&eng, &surf, canvas, &pose, &inter, &off_y));

            /* 2d. 验证第 1 段连招双颊暖粉腮红采用柔和着色（对近白底不饱和过曝成 0xFFFF 且显暖红倾向） */
            memset(canvas, 0, 466u * 466u * sizeof(uint16_t));
            botbod_bbhd_surface_reset(&surf, 466u, 466u, 60u);
            /* 把浅奶白像素填入底图脸颊处测试着色不泛白 */
            const uint16_t cream_px = (uint16_t)((29u << 11) | (58u << 5) | 27u);
            for (size_t i = 0; i < 466u * 466u; ++i) {
                eng.layers[BOTBOD_BBHD_LAYER_BASE_MASTER].rgb565[i] = cream_px;
            }
            if (eng.layers[BOTBOD_BBHD_LAYER_SMILE_DEEP].rgb565) {
                size_t sn = (size_t)eng.layers[BOTBOD_BBHD_LAYER_SMILE_DEEP].w *
                            (size_t)eng.layers[BOTBOD_BBHD_LAYER_SMILE_DEEP].h;
                for (size_t i = 0; i < sn; ++i) {
                    eng.layers[BOTBOD_BBHD_LAYER_SMILE_DEEP].rgb565[i] = cream_px;
                }
            }
            pose.state = BOTBOD_BBHD_STATE_IDLE;
            pose.time_ms = 1200u;
            pose.state_ms = 1200u;
            inter.tap_active = false;
            inter.combo_stage = 1u;
            inter.combo_age_ms = 1100u; /* sin(pi/2)=1.0 最大腮红强度 */
            assert(botbod_bbhd_engine_render_frame_ex(&eng, &surf, canvas, &pose, &inter, &off_y));
            uint16_t cheek_px = canvas[(size_t)262u * 466u + (size_t)134u];
            unsigned cr5 = (cheek_px >> 11) & 31u;
            unsigned cg6 = (cheek_px >> 5) & 63u;
            unsigned cb5 = cheek_px & 31u;
            /* 确认脸颊着色偏暖红且未过曝成纯白 (31,63,31) */
            assert(cheek_px != 0xFFFFu);
            assert(cr5 >= 29u && cg6 < 54u && cb5 < 25u);

            /* 2e. 验证半闭眼（BLINK_HALF）瞬间不叠加双眸高光星点到眼皮上 */
            memset(canvas, 0, 466u * 466u * sizeof(uint16_t));
            botbod_bbhd_surface_reset(&surf, 466u, 466u, 60u);
            for (size_t i = 0; i < 466u * 466u; ++i) {
                eng.layers[BOTBOD_BBHD_LAYER_BASE_MASTER].rgb565[i] = 0x0021u;
            }
            if (eng.layers[BOTBOD_BBHD_LAYER_BLINK_HALF].rgb565) {
                size_t bn = (size_t)eng.layers[BOTBOD_BBHD_LAYER_BLINK_HALF].w *
                            (size_t)eng.layers[BOTBOD_BBHD_LAYER_BLINK_HALF].h;
                for (size_t i = 0; i < bn; ++i) {
                    eng.layers[BOTBOD_BBHD_LAYER_BLINK_HALF].rgb565[i] = 0x0021u;
                }
            }
            inter.combo_stage = 2u;
            inter.combo_age_ms = 20u; /* 第 2 段连招 <60ms 处于 BLINK_HALF */
            assert(botbod_bbhd_engine_render_frame_ex(&eng, &surf, canvas, &pose, &inter, &off_y));
            /* 左右眼高光坐标 (169, 203) 必须保持原样 0x0021，不得被画上白点 */
            assert(canvas[(size_t)203u * 466u + (size_t)169u] == 0x0021u);

            /* 2f. 验证按需模式下缺失 WORK_LEFT / WORK_RIGHT 图层时进入 WORKING 状态不空指针崩溃 */
            if (eng.layers[BOTBOD_BBHD_LAYER_WORK_LEFT].rgb565) {
                stub_bbhd_free(eng.layers[BOTBOD_BBHD_LAYER_WORK_LEFT].rgb565, NULL);
                eng.layers[BOTBOD_BBHD_LAYER_WORK_LEFT].rgb565 = NULL;
            }
            if (eng.layers[BOTBOD_BBHD_LAYER_WORK_RIGHT].rgb565) {
                stub_bbhd_free(eng.layers[BOTBOD_BBHD_LAYER_WORK_RIGHT].rgb565, NULL);
                eng.layers[BOTBOD_BBHD_LAYER_WORK_RIGHT].rgb565 = NULL;
            }
            inter.tap_active = false;
            inter.combo_stage = 0u;
            pose.state = BOTBOD_BBHD_STATE_WORKING;
            for (uint32_t step = 0; step < 6u; ++step) {
                pose.time_ms = 2000u + step * 500u;
                pose.state_ms = step * 500u;
                assert(botbod_bbhd_engine_render_frame_ex(&eng, &surf, canvas, &pose, &inter, &off_y));
            }

            free(canvas);
            botbod_bbhd_engine_unload(&eng, stub_bbhd_free, NULL);

            /* 2g. 验证按需稀疏差分全闭环（attach+prepare_state）与空白底图全量重绘 100% 逐比特等价且零泄漏 */
            {
                botbod_bbhd_engine_t sp_eng;
                botbod_bbhd_engine_t ref_eng;
                memset(&sp_eng, 0, sizeof(sp_eng));
                memset(&ref_eng, 0, sizeof(ref_eng));

                /* 用独立确定性基准图构造两套完全相同像素的引擎：sp_eng 走稀疏差分增量，ref_eng 逐帧重置全量画 */
                uint16_t *master_ref = (uint16_t *)calloc(466u * 466u, sizeof(uint16_t));
                assert(master_ref != NULL);
                for (uint16_t y = 0u; y < 466u; ++y) {
                    for (uint16_t x = 0u; x < 466u; ++x) {
                        master_ref[(size_t)y * 466u + x] =
                            (uint16_t)((((x >> 4) & 15u) << 11) | (((y >> 3) & 31u) << 5) | (((x ^ y) >> 4) & 15u));
                    }
                }
                /* 把每一层的精确原点 (x,y) 映射到 master_ref：对 stub 用简化统一策略，随后将 sp_eng 解码结果拷贝给 ref_eng */
                assert(botbod_bbhd_engine_attach(&sp_eng, &bbhd, stub_bbhd_decode_sparse_test,
                                                 stub_bbhd_free, master_ref, 3u * 1024u * 1024u));
                for (int st = 0; st < (int)BOTBOD_BBHD_STATE_COUNT; ++st) {
                    assert(botbod_bbhd_engine_prepare_state(&sp_eng, (botbod_bbhd_state_t)st));
                }
                /* 克隆 sp_eng 全部已归一化像素到 ref_eng（ref_eng 不走 prepare_state 稀疏表，纯常规渲染） */
                ref_eng.width = sp_eng.width;
                ref_eng.height = sp_eng.height;
                ref_eng.fps = sp_eng.fps;
                ref_eng.coverage = sp_eng.coverage;
                ref_eng.loaded = true;
                for (size_t lid = 0; lid < BOTBOD_BBHD_LAYER_COUNT; ++lid) {
                    ref_eng.layers[lid] = sp_eng.layers[lid];
                    if (sp_eng.layers[lid].rgb565) {
                        size_t nbytes = (size_t)sp_eng.layers[lid].w * (size_t)sp_eng.layers[lid].h * sizeof(uint16_t);
                        ref_eng.layers[lid].rgb565 = (uint16_t *)malloc(nbytes);
                        assert(ref_eng.layers[lid].rgb565 != NULL);
                        memcpy(ref_eng.layers[lid].rgb565, sp_eng.layers[lid].rgb565, nbytes);
                    }
                }

                uint16_t *fb_sp = (uint16_t *)calloc(466u * 466u, sizeof(uint16_t));
                uint16_t *fb_ref = (uint16_t *)calloc(466u * 466u, sizeof(uint16_t));
                assert(fb_sp != NULL && fb_ref != NULL);
                botbod_bbhd_surface_state_t sp_surf;
                botbod_bbhd_surface_reset(&sp_surf, 466u, 466u, 60u);

                /* 连续跑 72 帧：覆盖 IDLE 微笑渐变、眨眼三层、SPEAKING 双层口型、CELEBRATE 淡入、WAKING 切底图、四段连招 */
                const botbod_bbhd_state_t seq_states[6] = {
                    BOTBOD_BBHD_STATE_IDLE,
                    BOTBOD_BBHD_STATE_SPEAKING,
                    BOTBOD_BBHD_STATE_CELEBRATE,
                    BOTBOD_BBHD_STATE_WORKING,
                    BOTBOD_BBHD_STATE_WAKING,
                    BOTBOD_BBHD_STATE_IDLE,
                };
                for (uint32_t f = 0u; f < 72u; ++f) {
                    botbod_bbhd_state_t st = seq_states[f / 12u];
                    uint32_t sms = (f % 12u) * 33u;
                    /* 在第 0 组中间故意命中自然眨眼窗口 2750..2950ms */
                    if (f >= 6u && f < 12u) {
                        sms = 2740u + (f - 6u) * 35u;
                    }
                    botbod_bbhd_pose_t tp = {
                        .state = st,
                        .time_ms = f * 33u,
                        .state_ms = sms,
                        .audio_level = (st == BOTBOD_BBHD_STATE_SPEAKING) ? 0.55f : 0.0f,
                        .speaking_live = false,
                        .happy = 0.0f,
                    };
                    botbod_bbhd_interact_t ti = {
                        .tap_active = (f == 65u),
                        .tap_x = 200u,
                        .tap_y = 210u,
                        .tap_age_ms = 60u,
                        .combo_stage = (f >= 62u && f < 68u) ? (uint8_t)((f - 62u) % 4u + 1u) : 0u,
                        .combo_age_ms = (f - 62u) * 40u,
                    };
                    int q_sp = 0, q_ref = 0;
                    assert(botbod_bbhd_engine_render_frame_q8(&sp_eng, &sp_surf, fb_sp, &tp, &ti, &q_sp));

                    /* 参考引擎每次全新表面从空白底图全量绘制，验证逐比特 100% 零偏差 */
                    botbod_bbhd_surface_state_t ref_surf;
                    botbod_bbhd_surface_reset(&ref_surf, 466u, 466u, 60u);
                    ref_eng.smooth_level = sp_eng.smooth_level;
                    ref_eng.quiet_ms = sp_eng.quiet_ms;
                    ref_eng.heard_voice = sp_eng.heard_voice;
                    ref_eng.last_time_ms = tp.time_ms;
                    ref_eng.last_state = tp.state;
                    assert(botbod_bbhd_engine_render_frame_q8(&ref_eng, &ref_surf, fb_ref, &tp, &ti, &q_ref));
                    assert(q_sp == q_ref);
                    assert(memcmp(fb_sp, fb_ref, 466u * 466u * sizeof(uint16_t)) == 0);
                }

                free(fb_sp);
                free(fb_ref);
                free(master_ref);
                botbod_bbhd_engine_unload(&sp_eng, stub_bbhd_free, NULL);
                botbod_bbhd_engine_unload(&ref_eng, stub_bbhd_free, NULL);
            }
        }
        free(raw);
    }

    /* 3. 验证串口配网、botbod_device_id 绑定、错误前缀对齐 error 与免蓝牙自激活 */
    botbod_prov_early_init();
    botbod_ui_early_init();
    botbod_prov_set_ops(&k_stub_ops);
    botbod_prov_reset_state();
    assert(botbod_validate_bbsdk_token("bbsdk_abcDEF0123456789"));
    assert(!botbod_validate_bbsdk_token("legacy_invalid_token_12345"));
    assert(botbod_validate_device_id("bb-waveshare-175c-deadbeef"));
    assert(!botbod_validate_device_id("bad id\n>evil"));

    char norm_url[256], norm_host[256], ws_url[320];
    assert(botbod_normalize_hub_url("https://Hub.BotBod.Invalid:8443/path",
                                    norm_url, sizeof(norm_url),
                                    norm_host, sizeof(norm_host)));
    assert(strcmp(norm_url, "https://hub.botbod.invalid:8443") == 0);
    assert(strcmp(norm_host, "hub.botbod.invalid") == 0);
    assert(botbod_build_bbp_ws_url(norm_url, ws_url, sizeof(ws_url)));
    assert(strcmp(ws_url, "wss://hub.botbod.invalid:8443/ws/bbp-lite/v1") == 0);

    char reply[BOTBOD_SERIAL_REPLY_MAX];
    assert(botbod_serial_handle_line(">version", reply, sizeof(reply)));
    assert(strcmp(reply, "@version 0.3.0") == 0);
    assert(botbod_serial_handle_line(">botbod_token=bad", reply, sizeof(reply)));
    assert(strcmp(reply, "@botbod_token error invalid") == 0);
    assert(botbod_serial_handle_line(">botbod_hub=ftp://bad", reply, sizeof(reply)));
    assert(strcmp(reply, "@botbod_hub error invalid") == 0);
    assert(botbod_serial_handle_line(">botbod_device_id=bad id!", reply, sizeof(reply)));
    assert(strcmp(reply, "@botbod_device_id error invalid") == 0);

    assert(botbod_serial_handle_line(">botbod_device_id=bb-bound-9988", reply, sizeof(reply)));
    assert(strcmp(reply, "@botbod_device_id ok") == 0);
    /* 验证含尾随合法空格的 Wi-Fi 名称与口令 100% 原样保真，严禁静默裁剪 */
    assert(botbod_serial_handle_line(">wifi.ssid=LabAP \r\n", reply, sizeof(reply)));
    assert(strcmp(reply, "@wifi.ssid ok") == 0);
    assert(botbod_serial_handle_line(">wifi.pass=Pass1234  \r\n", reply, sizeof(reply)));
    assert(strcmp(reply, "@wifi.pass ok") == 0);
    assert(botbod_serial_handle_line(">botbod_hub=https://hub.botbod.invalid", reply, sizeof(reply)));
    assert(strcmp(reply, "@botbod_hub ok") == 0);
    assert(botbod_serial_handle_line(">botbod_token=bbsdk_validToken_01234567", reply, sizeof(reply)));
    assert(strcmp(reply, "@botbod_token ok") == 0);

    uint32_t backoff = 0;
    assert(botbod_activate_step(&backoff) == BOTBOD_ACT_WAIT_WIFI);
    assert(botbod_serial_handle_line(">wifi.connect", reply, sizeof(reply)));
    assert(strcmp(reply, "@wifi.connect ok") == 0);
    assert(strcmp(s_last_wifi_ssid, "LabAP ") == 0);
    assert(strcmp(s_last_wifi_pass, "Pass1234  ") == 0);
    assert(botbod_activate_step(&backoff) == BOTBOD_ACT_MINT_OK);
    assert(s_prov_ok);
    /* 验证 /device_token/mint 发送的 device_id 精确使用串口绑定的 bb-bound-9988 */
    assert(strcmp(s_last_mint_did, "bb-bound-9988") == 0);

    /* 4. 验证五大串口设置完全对齐 web/device-settings.js 契约、越界拦截与单次 NVS 落盘（杜绝双倍擦写） */
    int nvs_before = s_nvs_set_calls;
    assert(botbod_serial_handle_line(">brightness=65", reply, sizeof(reply)));
    assert(strcmp(reply, "cmd brightness=65 -> ok") == 0);
    assert(s_nvs_set_calls == nvs_before + 1);
    assert(botbod_serial_handle_line(">brightness=5", reply, sizeof(reply)));
    assert(strcmp(reply, "cmd brightness=5 -> error") == 0);
    assert(s_nvs_set_calls == nvs_before + 1);
    nvs_before = s_nvs_set_calls;
    assert(botbod_serial_handle_line(">sleep=180", reply, sizeof(reply)));
    assert(strcmp(reply, "cmd sleep=180 -> ok") == 0);
    assert(s_nvs_set_calls == nvs_before + 1);
    assert(botbod_serial_handle_line(">sleep=9999", reply, sizeof(reply)));
    assert(strcmp(reply, "cmd sleep=9999 -> error") == 0);
    nvs_before = s_nvs_set_calls;
    assert(botbod_serial_handle_line(">volume=42", reply, sizeof(reply)));
    assert(strcmp(reply, "cmd volume=42 -> ok") == 0);
    assert(s_nvs_set_calls == nvs_before + 1);
    nvs_before = s_nvs_set_calls;
    assert(botbod_serial_handle_line(">speaker=0", reply, sizeof(reply)));
    assert(strcmp(reply, "cmd speaker=0 -> ok") == 0);
    assert(s_nvs_set_calls == nvs_before + 1);
    nvs_before = s_nvs_set_calls;
    assert(botbod_serial_handle_line(">mic_gain=18", reply, sizeof(reply)));
    assert(strcmp(reply, "cmd mic_gain=18 -> ok") == 0);
    assert(s_nvs_set_calls == nvs_before + 1);
    assert(botbod_serial_handle_line(">mic_gain=40", reply, sizeof(reply)));
    assert(strcmp(reply, "cmd mic_gain=40 -> error") == 0);

    /* 验证夜间免打扰开关（dnd）与圆屏双语切换（lang）串口闭环、单次写 NVS 及回调失败不写 NVS */
    nvs_before = s_nvs_set_calls;
    assert(botbod_serial_handle_line(">dnd=1", reply, sizeof(reply)));
    assert(strcmp(reply, "cmd dnd=1 -> ok") == 0);
    assert(s_dnd == true && s_nvs_set_calls == nvs_before + 1);
    assert(botbod_serial_handle_line(">dnd=maybe", reply, sizeof(reply)));
    assert(strcmp(reply, "cmd dnd=maybe -> error") == 0);
    s_stub_reject_lang = true;
    nvs_before = s_nvs_set_calls;
    assert(botbod_serial_handle_line(">lang=en", reply, sizeof(reply)));
    assert(strcmp(reply, "cmd lang=en -> error") == 0);
    assert(s_nvs_set_calls == nvs_before && strcmp(s_lang, "zh") == 0);
    s_stub_reject_lang = false;
    nvs_before = s_nvs_set_calls;
    assert(botbod_serial_handle_line(">lang=en", reply, sizeof(reply)));
    assert(strcmp(reply, "cmd lang=en -> ok") == 0);
    assert(strcmp(s_lang, "en") == 0 && s_nvs_set_calls == nvs_before + 1);
    assert(botbod_serial_handle_line(">lang=fr", reply, sizeof(reply)));
    assert(strcmp(reply, "cmd lang=fr -> error") == 0);

    /* 验证 >reboot 正确回执 @reboot ok 并调用重启回调 */
    assert(botbod_serial_handle_line(">reboot", reply, sizeof(reply)));
    assert(strcmp(reply, "@reboot ok") == 0);
    assert(s_restarts == 1);

    /* 验证 avatar.motion.* 扩展串口命令（含未刷 bb_media 拒绝切换且绝不污染 NVS） */
    assert(botbod_serial_handle_line(">avatar.motion.packs", reply, sizeof(reply)));
    assert(strstr(reply, "starling-fluff") != NULL &&
           strstr(reply, "bod-capsule-3d") != NULL &&
           strstr(reply, "botbod-pixel") != NULL);
    s_stub_reject_3d = true;
    nvs_before = s_nvs_set_calls;
    assert(botbod_serial_handle_line(">avatar.motion.select=bod-capsule-3d", reply, sizeof(reply)));
    assert(strcmp(reply, "@avatar.motion.select error unavailable") == 0);
    assert(s_nvs_set_calls == nvs_before && strcmp(s_avatar_pack, "starling-fluff") == 0);
    s_stub_reject_3d = false;
    nvs_before = s_nvs_set_calls;
    assert(botbod_serial_handle_line(">avatar.motion.select=bod-capsule-3d", reply, sizeof(reply)));
    assert(strcmp(reply, "@avatar.motion.select ok bod-capsule-3d") == 0);
    assert(s_nvs_set_calls == nvs_before + 1);
    assert(botbod_serial_handle_line(">avatar.motion.select=botbod-pixel", reply, sizeof(reply)));
    assert(strcmp(reply, "@avatar.motion.select ok botbod-pixel") == 0);
    assert(botbod_serial_handle_line(">avatar.motion.select=unknown", reply, sizeof(reply)));
    assert(strcmp(reply, "@avatar.motion.select error unknown_pack") == 0);
    assert(botbod_serial_handle_line(">avatar.motion.status", reply, sizeof(reply)));
    assert(strstr(reply, "\"pack\":\"botbod-pixel\"") != NULL);

    /* 验证 @status 返回嵌套 device 对象与全部持久化字段 */
    assert(botbod_serial_handle_line(">status", reply, sizeof(reply)));
    assert(strstr(reply, "\"node_id\":\"bb-bound-9988\"") != NULL);
    assert(strstr(reply, "\"protocol\":\"bbp_lite\"") != NULL);
    assert(strstr(reply, "\"provisioned\":true") != NULL);
    assert(strstr(reply, "\"dnd\":true") != NULL);
    assert(strstr(reply, "\"lang\":\"en\"") != NULL);
    assert(strstr(reply, "\"device\":{\"brightness\":65,\"sleep\":180,\"volume\":42,\"speaker\":false,\"mic_gain\":18}") != NULL);

    /* 5. 验证 466x466 圆屏安全区几何、中枢动态 bot.list 同步、审批队列与双边沿抢占 */
    botbod_ui_core_reset();
    assert(botbod_ui_get_bot_count() == 5);
    botbod_ui_bot_entry_t synced_bots[2];
    memset(synced_bots, 0, sizeof(synced_bots));
    strcpy(synced_bots[0].id, "alpha-agent");
    strcpy(synced_bots[0].display_name, "Alpha 助理");
    strcpy(synced_bots[1].id, "beta-agent");
    strcpy(synced_bots[1].display_name, "Beta 助理");
    assert(botbod_ui_update_bots(synced_bots, 2u, "beta-agent"));
    assert(botbod_ui_get_bot_count() == 2u);
    botbod_ui_snapshot_t bsnap;
    botbod_ui_get_snapshot(&bsnap);
    assert(bsnap.bots_rev == 1u);
    assert(strcmp(bsnap.active_bot_id, "beta-agent") == 0);
    assert(strcmp(bsnap.active_bot_display, "Beta 助理") == 0);
    char cycled_id[BOTBOD_BOT_ID_MAX + 1] = "";
    assert(botbod_ui_cycle_next_bot(cycled_id, sizeof(cycled_id)));
    assert(strcmp(cycled_id, "alpha-agent") == 0);
    /* 验证轻量活跃智能体与审批存在性查询接口及英文模式 Toast / 默认审批按钮双语 */
    char q_id[BOTBOD_BOT_ID_MAX + 1] = "";
    char q_name[BOTBOD_DISPLAY_NAME_MAX + 1] = "";
    assert(botbod_ui_get_active_bot(q_id, sizeof(q_id), q_name, sizeof(q_name)));
    assert(strcmp(q_id, "alpha-agent") == 0 && strcmp(q_name, "Alpha 助理") == 0);
    assert(!botbod_ui_has_approval());

    botbod_ui_set_lang_en(true);
    assert(botbod_ui_is_lang_en());
    assert(botbod_ui_set_active_bot("beta-agent", NULL));
    botbod_ui_get_snapshot(&bsnap);
    assert(strncmp(bsnap.toast_text, "Switched: ", 10u) == 0);

    botbod_round_layout_t layout;
    botbod_ui_compute_round_layout(466, 466, &layout);
    assert(layout.safe_circle_diam == 446);
    assert(layout.safe_square_edge == 315);

    botbod_ui_approval_item_t ap;
    memset(&ap, 0, sizeof(ap));
    strcpy(ap.approval_id, "11111111-1111-4111-8111-111111111111");
    strcpy(ap.interaction_id, "22222222-2222-4222-8222-222222222222");
    strcpy(ap.nonce_token, "nonce_0123456789abcdef0123456789abcdef");
    strcpy(ap.title, "高危操作审批");
    strcpy(ap.summary, "确认发送外部消息");
    ap.ttl_seconds = 60;
    ap.deadline_ms = 50000ULL;
    assert(botbod_ui_enqueue_approval(&ap));
    assert(botbod_ui_has_approval());
    botbod_ui_get_snapshot(&bsnap);
    /* 非多选项审批补充本地按钮提示文案时，has_remote_options 必须保持为 false */
    assert(bsnap.current.has_remote_options == false);
    assert(strcmp(bsnap.current.options[0], "Approve [BOOT]") == 0);
    assert(strcmp(bsnap.current.options[1], "Deny [PWR]") == 0);
    botbod_ui_set_lang_en(false);

    int chosen = -1;
    botbod_ui_approval_item_t decided;
    uint32_t filt = botbod_ui_filter_buttons(BOTBOD_BTN_AUX_PRESS, &chosen, &decided);
    assert(chosen == 0 && filt == 0u);
    assert(decided.has_remote_options == false);
    assert(botbod_ui_filter_buttons(BOTBOD_BTN_AUX_RELEASE, &chosen, &decided) == 0u);
    assert(botbod_ui_filter_buttons(BOTBOD_BTN_AUX_PRESS, &chosen, &decided) == BOTBOD_BTN_AUX_PRESS);

    /* 远端显式下发 >=2 个多选项审批时，has_remote_options 必须为 true */
    botbod_ui_approval_item_t ap_multi;
    memset(&ap_multi, 0, sizeof(ap_multi));
    strcpy(ap_multi.approval_id, "33333333-3333-4333-8333-333333333333");
    strcpy(ap_multi.interaction_id, "44444444-4444-4444-8444-444444444444");
    strcpy(ap_multi.nonce_token, "nonce_abcdef0123456789abcdef01234567");
    strcpy(ap_multi.title, "多选项审批");
    ap_multi.ttl_seconds = 60;
    ap_multi.deadline_ms = 60000ULL;
    ap_multi.option_count = 3u;
    strcpy(ap_multi.options[0], "立即发布");
    strcpy(ap_multi.options[1], "稍后提醒");
    strcpy(ap_multi.options[2], "取消发布");
    assert(botbod_ui_enqueue_approval(&ap_multi));
    botbod_ui_get_snapshot(&bsnap);
    assert(bsnap.current.has_remote_options == true);
        assert(botbod_ui_decide_current(1, &decided));
    assert(decided.has_remote_options == true);
    assert(strcmp(decided.options[1], "稍后提醒") == 0);

    /* 5b. 审批卡片编号/版本/有效期绑定、防旧卡误选新卡、同批双键默认拒绝、提交中防双击、远端撤回与关麦串口 */
    {
        botbod_ui_core_reset();
        botbod_ui_approval_item_t ap_a = {0};
        botbod_ui_approval_item_t ap_b = {0};
        botbod_ui_approval_item_t exp_buf = {0};
        botbod_ui_approval_item_t dec_buf = {0};
        botbod_ui_snapshot_t snap_a = {0};
        strcpy(ap_a.approval_id, "aaaaaaaa-1111-4111-8111-111111111111");
        ap_a.deadline_ms = 100ULL;
        strcpy(ap_b.approval_id, "bbbbbbbb-2222-4222-8222-222222222222");
        ap_b.deadline_ms = 500ULL;
        assert(botbod_ui_enqueue_approval(&ap_a));
        assert(botbod_ui_enqueue_approval(&ap_b));
        botbod_ui_get_snapshot(&snap_a);
        assert(strcmp(snap_a.current.approval_id, ap_a.approval_id) == 0);
        assert(snap_a.current.card_version > 0u);

        /* A 过期后队首切换为 B：旧卡片快照与旧版本提交均必须被严格拒绝，绝不误选 B */
        assert(botbod_ui_expire_timeouts(101ULL, &exp_buf, 1u) == 1u);
        assert(!botbod_ui_decide_current(0, &dec_buf));
        assert(!botbod_ui_decide_bound(snap_a.current.approval_id, snap_a.current.card_version,
                                       0, 102ULL, &dec_buf));

        /* 刷新视图看到 B 后，验证同批双键（AUX+TALK 同时按下）默认拒绝而非优先允许 */
        botbod_ui_snapshot_t snap_b = {0};
        botbod_ui_get_snapshot(&snap_b);
        assert(strcmp(snap_b.current.approval_id, ap_b.approval_id) == 0);
        int dual_opt = -1;
        uint32_t dual_filt = botbod_ui_filter_buttons_at(
            BOTBOD_BTN_AUX_PRESS | BOTBOD_BTN_TALK_PRESS, 150ULL, true, &dual_opt, &dec_buf);
        assert(dual_filt == 0u);
        assert(dual_opt == 1); /* 故障闭锁：双键冲突默认拒绝 */
        assert(strcmp(dec_buf.approval_id, ap_b.approval_id) == 0);
        assert(dec_buf.submitting == true);
        /* 提交中期间重复点击必须被拦截，直到收到远端回执或撤回才移除卡片 */
        assert(!botbod_ui_begin_submit_bound(snap_b.current.approval_id, snap_b.current.card_version,
                                             0, 160ULL, &dec_buf));
        assert(botbod_ui_has_approval());
        assert(botbod_ui_revoke_approval_by_id(ap_b.approval_id));
        assert(!botbod_ui_has_approval());
        /* 归还双键释放边沿 */
        assert(botbod_ui_filter_buttons_at(BOTBOD_BTN_AUX_RELEASE | BOTBOD_BTN_TALK_RELEASE,
                                           170ULL, true, &dual_opt, &dec_buf) == 0u);

        /* 临界超时：now_ms >= deadline_ms 时同一锁内直接拒绝 */
        botbod_ui_approval_item_t ap_c = {0};
        strcpy(ap_c.approval_id, "cccccccc-3333-4333-8333-333333333333");
        ap_c.deadline_ms = 300ULL;
        assert(botbod_ui_enqueue_approval(&ap_c));
        botbod_ui_snapshot_t snap_c = {0};
        botbod_ui_get_snapshot(&snap_c);
        assert(!botbod_ui_decide_bound(snap_c.current.approval_id, snap_c.current.card_version,
                                       0, 300ULL, &dec_buf));
        assert(!botbod_ui_has_approval());

        /* 独立关麦串口指令与 @status 回读 */
        char mute_reply[BOTBOD_SERIAL_REPLY_MAX];
        assert(botbod_serial_handle_line(">mic_mute=1", mute_reply, sizeof(mute_reply)));
        assert(strcmp(mute_reply, "cmd mic_mute=1 -> ok") == 0);
        assert(botbod_serial_handle_line(">status", mute_reply, sizeof(mute_reply)));
        assert(strstr(mute_reply, "\"mic_muted\":true") != NULL);
        assert(botbod_serial_handle_line(">mic_mute=0", mute_reply, sizeof(mute_reply)));
        assert(strcmp(mute_reply, "cmd mic_mute=0 -> ok") == 0);

        /* 启动本地自检门控：配置迁移失败或输入任务创建失败均拒绝确认 OTA */
        botbod_boot_health_t bh = {
            .nvs_ok = true,
            .config_migrated_cleanly = true,
            .board_ok = true,
            .first_frame_ok = true,
            .ui_menu_ok = true,
            .input_task_ok = true,
        };
        assert(botbod_boot_self_check_ready(&bh));
        bh.config_migrated_cleanly = false;
        assert(!botbod_boot_self_check_ready(&bh));
        bh.config_migrated_cleanly = true;
        bh.input_task_ok = false;
        assert(!botbod_boot_self_check_ready(&bh));
        bh.input_task_ok = true;
        bh.first_frame_ok = false;
        assert(!botbod_boot_self_check_ready(&bh));
    }

    /* 6. 多线程并发压测（验证静态互斥锁在 ASan/UBSan 下无数据竞争与崩溃） */
    pthread_t ths[4];
    int tids[4] = {0, 1, 2, 3};
    for (int i = 0; i < 4; ++i) {
        assert(pthread_create(&ths[i], NULL, concurrent_worker, &tids[i]) == 0);
    }
    for (int i = 0; i < 4; ++i) {
        assert(pthread_join(ths[i], NULL) == 0);
    }

    /* 7. 验证 WebSocket 多片帧重组器（大文本分块、RFC6455 续传、穿插控制帧、大音频与超限丢弃恢复） */
    {
        uint8_t reasm_buf[4096];
        botbod_ws_reasm_t reasm;
        botbod_ws_reasm_msg_t msg;
        assert(!botbod_ws_reasm_init(&reasm, NULL, sizeof(reasm_buf)));
        assert(!botbod_ws_reasm_init(&reasm, reasm_buf, 1u));
        assert(botbod_ws_reasm_init(&reasm, reasm_buf, sizeof(reasm_buf)));

        /* 7a. 单帧超 1024 B 文本消息按 payload_offset / payload_len 分 3 块抵达 */
        char big_json[2500];
        memset(big_json, 'A', sizeof(big_json) - 1u);
        memcpy(big_json, "{\"type\":\"bot.list\",\"pad\":\"", 26u);
        memcpy(big_json + sizeof(big_json) - 3u, "\"}", 2u);
        big_json[sizeof(big_json) - 1u] = '\0';
        int total_txt = (int)(sizeof(big_json) - 1u);

        assert(botbod_ws_reasm_feed(&reasm, 0x01u, true, total_txt, 0,
                                    (const uint8_t *)big_json, 1024, &msg) ==
               BOTBOD_WS_REASM_INCOMPLETE);
        /* 中途穿插 Ping/Pong 控制帧绝不破坏进行中的重组 */
        const uint8_t ping_pl[4] = {'p', 'i', 'n', 'g'};
        assert(botbod_ws_reasm_feed(&reasm, 0x09u, true, 4, 0, ping_pl, 4, &msg) ==
               BOTBOD_WS_REASM_IGNORED);
        assert(botbod_ws_reasm_feed(&reasm, 0x0Au, true, 0, 0, NULL, 0, &msg) ==
               BOTBOD_WS_REASM_IGNORED);
        assert(botbod_ws_reasm_feed(&reasm, 0x01u, true, total_txt, 1024,
                                    (const uint8_t *)big_json + 1024, 1024, &msg) ==
               BOTBOD_WS_REASM_INCOMPLETE);
        assert(botbod_ws_reasm_feed(&reasm, 0x01u, true, total_txt, 2048,
                                    (const uint8_t *)big_json + 2048, total_txt - 2048, &msg) ==
               BOTBOD_WS_REASM_COMPLETE);
        assert(msg.opcode == 0x01u);
        assert(msg.len == (size_t)total_txt);
        assert(msg.data[msg.len] == '\0');
        assert(memcmp(msg.data, big_json, (size_t)total_txt) == 0);

        /* 7b. RFC 6455 多帧续传二进制音频（含首帧分块 + 续传帧 0x00 分块 + 零长度 fin=true 终结帧） */
        uint8_t big_pcm[3200];
        for (size_t i = 0; i < sizeof(big_pcm); ++i) {
            big_pcm[i] = (uint8_t)((i * 37u + 11u) & 0xFFu);
        }
        assert(botbod_ws_reasm_feed(&reasm, 0x02u, false, 1600, 0, big_pcm, 1000, &msg) ==
               BOTBOD_WS_REASM_INCOMPLETE);
        assert(botbod_ws_reasm_feed(&reasm, 0x02u, false, 1600, 1000, big_pcm + 1000, 600, &msg) ==
               BOTBOD_WS_REASM_INCOMPLETE);
        assert(botbod_ws_reasm_feed(&reasm, 0x09u, true, 4, 0, ping_pl, 4, &msg) ==
               BOTBOD_WS_REASM_IGNORED);
        assert(botbod_ws_reasm_feed(&reasm, 0x00u, false, 1600, 0, big_pcm + 1600, 900, &msg) ==
               BOTBOD_WS_REASM_INCOMPLETE);
        assert(botbod_ws_reasm_feed(&reasm, 0x00u, false, 1600, 900, big_pcm + 2500, 700, &msg) ==
               BOTBOD_WS_REASM_INCOMPLETE);
        assert(botbod_ws_reasm_feed(&reasm, 0x00u, true, 0, 0, NULL, 0, &msg) ==
               BOTBOD_WS_REASM_COMPLETE);
        assert(msg.opcode == 0x02u);
        assert(msg.len == sizeof(big_pcm));
        assert(memcmp(msg.data, big_pcm, sizeof(big_pcm)) == 0);

        /* 7c. 孤立续传帧忽略；超限多片帧安全丢弃直到 fin 结束，并无缝恢复解析下一合法帧 */
        assert(botbod_ws_reasm_feed(&reasm, 0x00u, true, 16, 0, big_pcm, 16, &msg) ==
               BOTBOD_WS_REASM_IGNORED);

        /* 发送超过 4096 B 上限的多片大帧（3000 + 3000），触发安全丢弃 */
        assert(botbod_ws_reasm_feed(&reasm, 0x02u, false, 3000, 0, big_pcm, 3000, &msg) ==
               BOTBOD_WS_REASM_INCOMPLETE);
        assert(botbod_ws_reasm_feed(&reasm, 0x00u, true, 3000, 0, big_pcm, 1500, &msg) ==
               BOTBOD_WS_REASM_DROPPED);
        assert(botbod_ws_reasm_feed(&reasm, 0x00u, true, 3000, 1500, big_pcm + 1500, 1500, &msg) ==
               BOTBOD_WS_REASM_DROPPED);

        /* 单帧直接超过上限（6000 B，按 2000 B 分 3 块）同样安全丢弃并在末块自动复位 */
        assert(botbod_ws_reasm_feed(&reasm, 0x01u, true, 6000, 0, big_pcm, 2000, &msg) ==
               BOTBOD_WS_REASM_DROPPED);
        assert(botbod_ws_reasm_feed(&reasm, 0x01u, true, 6000, 2000, big_pcm, 2000, &msg) ==
               BOTBOD_WS_REASM_DROPPED);
        assert(botbod_ws_reasm_feed(&reasm, 0x01u, true, 6000, 4000, big_pcm, 2000, &msg) ==
               BOTBOD_WS_REASM_DROPPED);

        /* 验证复位后紧接着的合法文本帧 100% 正常解析 */
        const char *ok_txt = "{\"type\":\"turn.done\",\"ok\":true}";
        assert(botbod_ws_reasm_feed(&reasm, 0x01u, true, (int)strlen(ok_txt), 0,
                                    (const uint8_t *)ok_txt, (int)strlen(ok_txt), &msg) ==
               BOTBOD_WS_REASM_COMPLETE);
        assert(msg.opcode == 0x01u && strcmp((const char *)msg.data, ok_txt) == 0);

        /* 7d. 偏移错乱触发丢弃与断连 reset 后无缝恢复 */
        assert(botbod_ws_reasm_feed(&reasm, 0x01u, true, 100, 0, (const uint8_t *)big_json, 40, &msg) ==
               BOTBOD_WS_REASM_INCOMPLETE);
        assert(botbod_ws_reasm_feed(&reasm, 0x01u, true, 100, 50, (const uint8_t *)big_json, 50, &msg) ==
               BOTBOD_WS_REASM_DROPPED);
        assert(botbod_ws_reasm_feed(&reasm, 0x01u, false, 20, 0, (const uint8_t *)ok_txt, 20, &msg) ==
               BOTBOD_WS_REASM_INCOMPLETE);
        botbod_ws_reasm_reset(&reasm);
        assert(botbod_ws_reasm_feed(&reasm, 0x01u, true, (int)strlen(ok_txt), 0,
                                    (const uint8_t *)ok_txt, (int)strlen(ok_txt), &msg) ==
               BOTBOD_WS_REASM_COMPLETE);
        assert(msg.opcode == 0x01u && strcmp((const char *)msg.data, ok_txt) == 0);

        /* 7e. 文本恰好满 cap - 1 字节（4095 B）合法，满 cap 字节（4096 B，无 '\0' 空间）安全丢弃 */
        uint8_t exact_txt[4096];
        memset(exact_txt, 'Z', sizeof(exact_txt));
        assert(botbod_ws_reasm_feed(&reasm, 0x01u, true, 4095, 0, exact_txt, 4095, &msg) ==
               BOTBOD_WS_REASM_COMPLETE);
        assert(msg.len == 4095u && msg.data[4095] == '\0');
        assert(botbod_ws_reasm_feed(&reasm, 0x01u, true, 4096, 0, exact_txt, 4096, &msg) ==
               BOTBOD_WS_REASM_DROPPED);
        /* 二进制恰好满 cap 字节（4096 B，无需 '\0'）合法 */
        assert(botbod_ws_reasm_feed(&reasm, 0x02u, true, 4096, 0, exact_txt, 4096, &msg) ==
               BOTBOD_WS_REASM_COMPLETE);
        assert(msg.opcode == 0x02u && msg.len == 4096u);

        /* 7f. 续传帧偏移 0 遭遇短读（data_len == 0）后幂等承接真实首块，不误杀整条消息 */
        assert(botbod_ws_reasm_feed(&reasm, 0x01u, false, 10, 0, (const uint8_t *)"{\"a\":\"123\"", 10, &msg) ==
               BOTBOD_WS_REASM_INCOMPLETE);
        assert(botbod_ws_reasm_feed(&reasm, 0x00u, true, 8, 0, NULL, 0, &msg) ==
               BOTBOD_WS_REASM_INCOMPLETE);
        assert(botbod_ws_reasm_feed(&reasm, 0x00u, true, 8, 0, (const uint8_t *)",\"b\":45}", 8, &msg) ==
               BOTBOD_WS_REASM_COMPLETE);
        assert(msg.opcode == 0x01u && msg.len == 18u);
        assert(strcmp((const char *)msg.data, "{\"a\":\"123\",\"b\":45}") == 0);

        /* 7g. 同帧续块声明 payload_len 或 fin 发生漂移时必须强制丢弃，杜绝吐出截断脏帧 */
        assert(botbod_ws_reasm_feed(&reasm, 0x01u, true, 100, 0, (const uint8_t *)big_json, 40, &msg) ==
               BOTBOD_WS_REASM_INCOMPLETE);
        assert(botbod_ws_reasm_feed(&reasm, 0x01u, true, 80, 40, (const uint8_t *)big_json + 40, 40, &msg) ==
               BOTBOD_WS_REASM_DROPPED);
        assert(botbod_ws_reasm_feed(&reasm, 0x01u, false, 100, 0, (const uint8_t *)big_json, 40, &msg) ==
               BOTBOD_WS_REASM_INCOMPLETE);
        assert(botbod_ws_reasm_feed(&reasm, 0x01u, true, 100, 40, (const uint8_t *)big_json + 40, 60, &msg) ==
               BOTBOD_WS_REASM_DROPPED);
        /* 确认异常丢弃复位后仍可正常解析下一合法帧 */
        assert(botbod_ws_reasm_feed(&reasm, 0x01u, true, (int)strlen(ok_txt), 0,
                                    (const uint8_t *)ok_txt, (int)strlen(ok_txt), &msg) ==
               BOTBOD_WS_REASM_COMPLETE);
        assert(msg.opcode == 0x01u && strcmp((const char *)msg.data, ok_txt) == 0);
    }

    /* 8. 验证局域网 mDNS 报文构造、防压缩指针死循环解析、Python 跨语言互操作与自动发现回退 */
    {
        uint8_t qbuf[128];
        size_t qlen = botbod_mdns_build_query("_botbod._tcp.local", BOTBOD_MDNS_TYPE_PTR,
                                              qbuf, sizeof(qbuf));
        assert(qlen > 20u);
        assert(qbuf[4] == 0u && qbuf[5] == 1u); /* QDCOUNT == 1 */

        /* 8a. 畸形压缩指针自环必须安全拒止不崩溃不死循环 */
        uint8_t bad_loop_pkt[32] = {
            0x00, 0x00, 0x84, 0x00, 0x00, 0x00, 0x00, 0x01, 0x00, 0x00, 0x00, 0x00,
            0xC0, 0x0C, 0x00, 0x01, 0x00, 0x01, 0x00, 0x00, 0x00, 0x3C, 0x00, 0x04,
            192, 168, 1, 20
        };
        botbod_mdns_result_t mres;
        assert(!botbod_mdns_parse_response(bad_loop_pkt, sizeof(bad_loop_pkt), &mres));

        /* 8b. 查询报文（QR=0）与 0.0.0.0 A 记录均必须拒绝 */
        assert(!botbod_mdns_parse_response(qbuf, qlen, &mres));
        char fb_url[BOTBOD_HUB_URL_MAX];
        assert(botbod_mdns_format_fallback_url(NULL, 0u, fb_url, sizeof(fb_url)));
        assert(strcmp(fb_url, "http://botbod.local:8080") == 0);

        /* 8c. 若传入 Python 端 build_mdns_response_packet 生成的真实报文，跨语言字节级互测 */
        if (mdns_pkt_path) {
            size_t pkt_sz = 0u;
            uint8_t *pkt_raw = read_whole_file(mdns_pkt_path, &pkt_sz);
            assert(botbod_mdns_parse_response(pkt_raw, pkt_sz, &mres));
            assert(mres.found);
            assert(strcmp(mres.ipv4, "192.168.50.88") == 0);
            assert(mres.port == 8088u);
            assert(strcmp(mres.hub_url, "http://192.168.50.88:8088") == 0);
            free(pkt_raw);
        }

        /* 8d. 验证 >botbod_hub=auto、>hub.discover 与自激活 mDNS 发现 / botbod.local 回退 */
        char mreply[BOTBOD_SERIAL_REPLY_MAX];
        s_prov_ok = false;
        s_wifi_ok = true;
        s_mint_status = 200;
        snprintf(s_stub_mdns_url, sizeof(s_stub_mdns_url), "http://192.168.50.88:8088");
        assert(botbod_serial_handle_line(">hub.discover", mreply, sizeof(mreply)));
        assert(strcmp(mreply, "@hub.discover ok http://192.168.50.88:8088") == 0);
        assert(botbod_serial_handle_line(">botbod_hub=auto", mreply, sizeof(mreply)));
        assert(strcmp(mreply, "@botbod_hub ok") == 0);
        assert(botbod_serial_handle_line(">botbod_token=bbsdk_mdns_auto_token_012345",
                                         mreply, sizeof(mreply)));
        uint32_t backoff = 0u;
        assert(botbod_activate_step(&backoff) == BOTBOD_ACT_MINT_OK);
        assert(strcmp(s_last_mint_hub, "http://192.168.50.88:8088") == 0);

        /* 模拟局域网多播静默，确认自动回退 http://botbod.local:8080 */
        s_prov_ok = false;
        s_stub_mdns_url[0] = '\0';
        assert(botbod_serial_handle_line(">botbod_hub=auto", mreply, sizeof(mreply)));
        assert(botbod_serial_handle_line(">hub.discover", mreply, sizeof(mreply)));
        assert(strcmp(mreply, "@hub.discover fallback http://botbod.local:8080") == 0);
        assert(botbod_activate_step(&backoff) == BOTBOD_ACT_MINT_OK);
        assert(strcmp(s_last_mint_hub, "http://botbod.local:8080") == 0);
    }

    /* 9. 验证免插线手机 SoftAP 配网门户（防 XSS、中文 UTF-8 表单解码、非法输入拦截与串口控制） */
    {
        char html[4608];
        size_t hlen = botbod_portal_render_html(
            "bb-<script>alert(1)</script>",
            "BotBod-Setup-9999",
            "auto",
            html, sizeof(html));
        assert(hlen > 200u);
        assert(strstr(html, "<script>") == NULL);
        assert(strstr(html, "&lt;script&gt;") != NULL);

        /* 9a-0. 极限长转义中枢地址在 4608 B 缓冲下仍须完整渲染不断尾 */
        char long_hub[256];
        snprintf(long_hub, sizeof(long_hub), "https://hub.example.invalid/");
        while (strlen(long_hub) + 4u < sizeof(long_hub) - 1u) {
            strcat(long_hub, "a&b\"");
        }
        size_t long_len = botbod_portal_render_html(
            "bb-175c-long-device-id-0123456789abcdef",
            "BotBod-Setup-9999",
            long_hub,
            html, sizeof(html));
        assert(long_len > 2500u && long_len < sizeof(html));
        assert(strstr(html, "</html>") != NULL);

        botbod_portal_form_t form;
        char err[128] = "";
        /* 9a. 中文 UTF-8 SSID（"客厅Wi-Fi"）+ 合法密码 + auto 中枢 + 合法 bbsdk_ 令牌 */
        const char *good_body =
            "ssid=%E5%AE%A2%E5%8E%85+Wi-Fi&pass=HomePass2026&hub_url=auto"
            "&token=bbsdk_softap_phone_token_9988&device_id=bb-phone-01";
        assert(botbod_portal_parse_urlencoded(good_body, strlen(good_body),
                                              &form, err, sizeof(err)));
        assert(strcmp(form.ssid, "\xE5\xAE\xA2\xE5\x8E\x85 Wi-Fi") == 0);
        assert(strcmp(form.password, "HomePass2026") == 0);
        assert(form.hub_auto);
        assert(strcmp(form.device_id, "bb-phone-01") == 0);

        s_prov_ok = false;
        assert(botbod_portal_apply_form(&form, err, sizeof(err)));
        assert(strcmp(s_last_wifi_ssid, "\xE5\xAE\xA2\xE5\x8E\x85 Wi-Fi") == 0);
        assert(strcmp(s_device_id, "bb-phone-01") == 0);
        botbod_portal_wipe_form(&form);
        assert(form.password[0] == '\0' && form.sdk_token[0] == '\0');

        /* 9b. 过短 Wi-Fi 密码与非法令牌必须拦截并清空敏感缓冲 */
        const char *bad_pass = "ssid=MyHome&pass=12345&hub_url=auto";
        assert(!botbod_portal_parse_urlencoded(bad_pass, strlen(bad_pass),
                                               &form, err, sizeof(err)));
        assert(form.password[0] == '\0');

        const char *bad_tok = "ssid=MyHome&pass=12345678&token=wrong_prefix_123456";
        assert(!botbod_portal_parse_urlencoded(bad_tok, strlen(bad_tok),
                                               &form, err, sizeof(err)));
        assert(form.sdk_token[0] == '\0');

        /* 9c. 串口 >portal.start 与 >portal.stop 闭环 */
        char preply[BOTBOD_SERIAL_REPLY_MAX];
        assert(botbod_serial_handle_line(">portal.start", preply, sizeof(preply)));
        assert(strcmp(preply, "@portal.start ok") == 0 && s_stub_softap_active);
        assert(botbod_serial_handle_line(">portal.stop", preply, sizeof(preply)));
        assert(strcmp(preply, "@portal.stop ok") == 0 && !s_stub_softap_active);
    }

    /* 10. 验证全链路 UTF-8 多字节完整边界拷贝/尾部修剪与超长中文 UI 字段防半字乱码 */
    {
        /* 本地严格 RFC 3629 UTF-8 合法性验证（检查无孤立续字节、无残缺尾字节、无代理区/过长编码） */
        const char *utf8_cases[16];
        size_t utf8_case_n = 0u;

        char buf[32];
        assert(botbod_utf8_copy(NULL, 0u, "abc") == 0u);
        buf[0] = 'X';
        assert(botbod_utf8_copy(buf, 1u, "北京") == 0u && buf[0] == '\0');

        const char *zh8 = "北京上海深圳云伞"; /* 8 字 × 3 字节 = 24 字节 */
        for (size_t cap = 2u; cap <= 12u; ++cap) {
            size_t written = botbod_utf8_copy(buf, cap, zh8);
            assert(written < cap);
            assert((written % 3u) == 0u);
            assert(written == ((cap - 1u) / 3u) * 3u);
            assert(buf[written] == '\0');
            assert(memcmp(buf, zh8, written) == 0);
        }

        /* 含非法孤立续字节、0xFF、过长编码 \xC0\xAF、代理区 \xED\xA0\x80 与尾部半字 \xE6\xB7 */
        const char dirty_utf8[] =
            "\x80\xFF\xE5\x8C\x97\xC0\xAF\xE6\xB7\xB1\xED\xA0\x80\xE5\x9C\xB3\xE6\xB7";
        size_t clean_len = botbod_utf8_copy(buf, sizeof(buf), dirty_utf8);
        assert(strcmp(buf, "北深圳") == 0 && clean_len == strlen("北深圳"));

        /* 4 字节 Emoji + 中文在任意极窄缓冲下截断均不得残留残缺字节 */
        const char *emoji_zh = "A\xF0\x9F\x9A\x80深";
        assert(botbod_utf8_copy(buf, 5u, emoji_zh) == 1u && strcmp(buf, "A") == 0);
        assert(botbod_utf8_copy(buf, 6u, emoji_zh) == 5u && strcmp(buf, "A\xF0\x9F\x9A\x80") == 0);
        assert(botbod_utf8_copy(buf, 8u, emoji_zh) == 5u && strcmp(buf, "A\xF0\x9F\x9A\x80") == 0);
        assert(botbod_utf8_copy(buf, 9u, emoji_zh) == 8u && strcmp(buf, emoji_zh) == 0);

        /* 模拟 snprintf 强行截断 3 字节汉字后通过 botbod_utf8_trim_tail_inplace 恢复完整码点 */
        char raw_trunc[10];
        memcpy(raw_trunc, zh8, 8u);
        raw_trunc[8] = '\0'; /* 第 3 字“上”被截成 2 字节残片 */
        assert(botbod_utf8_trim_tail_inplace(raw_trunc, sizeof(raw_trunc)) == 6u);
        assert(strcmp(raw_trunc, "北京") == 0);
        memcpy(raw_trunc, zh8, 7u);
        raw_trunc[7] = '\0'; /* 第 3 字“上”被截成 1 字节残片 */
        assert(botbod_utf8_trim_tail_inplace(raw_trunc, sizeof(raw_trunc)) == 6u);
        assert(strcmp(raw_trunc, "北京") == 0);

        /* 验证超长中文智能体名、Toast 与审批字段经 UI 核心截断后仍 100% 为合法 UTF-8 */
        botbod_ui_core_reset();
        botbod_ui_set_lang_en(false);
        botbod_ui_bot_entry_t long_bots[1];
        memset(long_bots, 0, sizeof(long_bots));
        strcpy(long_bots[0].id, "long-zh-bot");
        botbod_utf8_copy(long_bots[0].display_name, sizeof(long_bots[0].display_name),
                         "北京上海深圳广州杭州成都重庆武汉西安南京苏州咖啡雨伞超级助手");
        assert(botbod_ui_update_bots(long_bots, 1u, "long-zh-bot"));
        assert(botbod_ui_set_active_bot("long-zh-bot", NULL));

        botbod_ui_snapshot_t zsnap;
        botbod_ui_get_snapshot(&zsnap);
        utf8_cases[utf8_case_n++] = zsnap.active_bot_display;
        utf8_cases[utf8_case_n++] = zsnap.toast_text;

        botbod_ui_show_toast("超长中文提示北京上海深圳广州杭州成都重庆武汉西安南京苏州雨伞云朵测试");
        botbod_ui_get_snapshot(&zsnap);
        utf8_cases[utf8_case_n++] = zsnap.toast_text;

        botbod_ui_approval_item_t zapp;
        memset(&zapp, 0, sizeof(zapp));
        strcpy(zapp.approval_id, "apr-utf8-01");
        strcpy(zapp.risk_level, "high");
        botbod_utf8_copy(zapp.title, sizeof(zapp.title),
                         "超长高危审批标题北京上海深圳广州杭州成都重庆武汉西安南京苏州雨伞云朵");
        botbod_utf8_copy(zapp.summary, sizeof(zapp.summary),
                         "超长高危审批说明包含北京上海深圳天气晴转多云雨伞咖啡高铁票会议纪要与系统配置确认");
        zapp.option_count = 2u;
        botbod_utf8_copy(zapp.options[0], sizeof(zapp.options[0]), "允许立即执行全部同步操作任务");
        botbod_utf8_copy(zapp.options[1], sizeof(zapp.options[1]), "拒绝执行并保留现有历史数据");
        zapp.ttl_seconds = 30;
        zapp.deadline_ms = 31000ULL;
        zapp.has_remote_options = true;
        assert(botbod_ui_enqueue_approval(&zapp));
        botbod_ui_get_snapshot(&zsnap);
        assert(zsnap.has_approval);
        utf8_cases[utf8_case_n++] = zsnap.current.title;
        utf8_cases[utf8_case_n++] = zsnap.current.summary;
        utf8_cases[utf8_case_n++] = zsnap.current.options[0];
        utf8_cases[utf8_case_n++] = zsnap.current.options[1];

        /* 直接向 botbod_ui_enqueue_approval 注入含残缺 UTF-8 字节与越界 option_count 的原始审批体，验证防御清洗 */
        botbod_ui_core_reset();
        botbod_ui_approval_item_t bad_app;
        memset(&bad_app, 0, sizeof(bad_app));
        strcpy(bad_app.approval_id, "apr-bad-utf8-02");
        strcpy(bad_app.risk_level, "high");
        static const char k_bad_title[] = "北京\xE4\xB8安全\xFF核验";
        static const char k_bad_summary[] = "上海\x80\xC0深圳\xE6\x9C";
        static const char k_bad_opt0[] = "允许\xE5\x90执行";
        static const char k_bad_opt1[] = "拒绝\xF0\x9F";
        memcpy(bad_app.title, k_bad_title, sizeof(k_bad_title) - 1u);
        memcpy(bad_app.summary, k_bad_summary, sizeof(k_bad_summary) - 1u);
        bad_app.option_count = 99u;
        memcpy(bad_app.options[0], k_bad_opt0, sizeof(k_bad_opt0) - 1u);
        memcpy(bad_app.options[1], k_bad_opt1, sizeof(k_bad_opt1) - 1u);
        bad_app.ttl_seconds = 30;
        bad_app.deadline_ms = 32000ULL;
        assert(botbod_ui_enqueue_approval(&bad_app));
        botbod_ui_snapshot_t bsnap;
        botbod_ui_get_snapshot(&bsnap);
        assert(bsnap.has_approval);
        assert(bsnap.current.option_count == BOTBOD_OPTIONS_MAX);
        assert(strcmp(bsnap.current.title, "北京安全核验") == 0);
        assert(strcmp(bsnap.current.summary, "上海深圳") == 0);
        assert(strcmp(bsnap.current.options[0], "允许执行") == 0);
        assert(strcmp(bsnap.current.options[1], "拒绝") == 0);
        utf8_cases[utf8_case_n++] = bsnap.current.title;
        utf8_cases[utf8_case_n++] = bsnap.current.summary;
        utf8_cases[utf8_case_n++] = bsnap.current.options[0];
        utf8_cases[utf8_case_n++] = bsnap.current.options[1];

        for (size_t ci = 0u; ci < utf8_case_n; ++ci) {
            const unsigned char *p = (const unsigned char *)utf8_cases[ci];
            assert(p != NULL && p[0] != '\0');
            while (*p != '\0') {
                if (p[0] < 0x80u) {
                    p += 1;
                } else if (p[0] >= 0xC2u && p[0] <= 0xDFu) {
                    assert((p[1] & 0xC0u) == 0x80u);
                    p += 2;
                } else if (p[0] >= 0xE0u && p[0] <= 0xEFu) {
                    assert((p[1] & 0xC0u) == 0x80u && (p[2] & 0xC0u) == 0x80u);
                    uint32_t cp = ((uint32_t)(p[0] & 0x0Fu) << 12) |
                                  ((uint32_t)(p[1] & 0x3Fu) << 6) |
                                  (uint32_t)(p[2] & 0x3Fu);
                    assert(cp >= 0x800u && !(cp >= 0xD800u && cp <= 0xDFFFu));
                    p += 3;
                } else if (p[0] >= 0xF0u && p[0] <= 0xF4u) {
                    assert((p[1] & 0xC0u) == 0x80u && (p[2] & 0xC0u) == 0x80u &&
                           (p[3] & 0xC0u) == 0x80u);
                    uint32_t cp = ((uint32_t)(p[0] & 0x07u) << 18) |
                                  ((uint32_t)(p[1] & 0x3Fu) << 12) |
                                  ((uint32_t)(p[2] & 0x3Fu) << 6) |
                                  (uint32_t)(p[3] & 0x3Fu);
                    assert(cp >= 0x10000u && cp <= 0x10FFFFu);
                    p += 4;
                } else {
                    assert(!"检测到非法或半字截断 UTF-8 字节流");
                }
            }
        }
    }

    /* 额外验证：审批提交中解卡不污染下张卡片视角 + 提交中宽限期绝不误发二次超时拒绝 */
    {
        botbod_ui_core_reset();
        botbod_ui_approval_item_t a1, a2, dec, exp_buf[4];
        memset(&a1, 0, sizeof(a1));
        memset(&a2, 0, sizeof(a2));
        strcpy(a1.approval_id, "apr-sub-1");
        a1.deadline_ms = 1000ULL;
        strcpy(a2.approval_id, "apr-sub-2");
        a2.deadline_ms = 9000ULL;
        assert(botbod_ui_enqueue_approval(&a1));
        assert(botbod_ui_enqueue_approval(&a2));
        /* 未提交前 revoke_submitting 必须返回 false */
        assert(!botbod_ui_revoke_submitting_approval());

        botbod_ui_snapshot_t s1;
        botbod_ui_get_snapshot(&s1);
        assert(s1.has_approval && strcmp(s1.current.approval_id, "apr-sub-1") == 0);
        assert(botbod_ui_begin_submit_bound(s1.current.approval_id, s1.current.card_version,
                                            0, 500ULL, &dec));
        /* 超过原 deadline 但在 5 秒宽限期内：不能移出，也不能放进 out_expired 补发拒绝 */
        assert(botbod_ui_expire_timeouts(1001ULL, exp_buf, 4) == 0u);
        assert(botbod_ui_has_approval());
        /* 收到错误帧或断线调用 revoke_submitting：安全移除队首，且不提前暴露 a2 */
        assert(botbod_ui_revoke_submitting_approval());
        assert(botbod_ui_has_approval());
        /* 再次测试宽限期满后静默本地解卡（out_expired=0） */
        botbod_ui_snapshot_t s2;
        botbod_ui_get_snapshot(&s2);
        assert(strcmp(s2.current.approval_id, "apr-sub-2") == 0);
        assert(botbod_ui_begin_submit_bound(s2.current.approval_id, s2.current.card_version,
                                            0, 8000ULL, &dec));
        assert(botbod_ui_expire_timeouts(14000ULL, exp_buf, 4) == 0u);
        assert(!botbod_ui_has_approval());
    }

    printf("PASS: botbod-esp32 host C99 harness (all checks + concurrency)\n");
    return 0;
}
