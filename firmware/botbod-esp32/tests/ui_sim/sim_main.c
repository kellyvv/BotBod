/*
 * Copyright (c) BotBod Contributors
 * BotBod 主机侧 LVGL 界面渲染预览器：驱动程序、场景系统与板级、应用层桩实现
 *
 * 作用：把固件的界面源码（main/botbod_ui_*.c）原样编译进主机可执行文件，
 * 在内存里的 466x466 RGB565 帧缓冲上渲染指定场景，再把这一帧写到文件，全程不需要真机。
 *
 * 本文件分为六部分：
 *   一、模拟时钟、日志与崩溃提示
 *   二、LVGL 显示与指针型输入设备
 *   三、board_hal.h、botbod_app_shared.h 与 botbod_disp.h 中全部函数的桩实现（界面源码
 *       自己实现的 botbod_ui_menu_ 系列除外）；头文件新增声明后请到这一部分补桩
 *   四、时间推进、切页与滚动
 *   五、场景表与场景动作；新增场景请到这一部分添加
 *   六、缺字检查、帧输出与入口函数
 * SPDX-License-Identifier: Apache-2.0
 */

#include "board_hal.h"
#include "botbod_app_shared.h"
#include "botbod_core.h"
#include "botbod_i18n.h"

#include <ctype.h>
#include <signal.h>
#include <stdarg.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

#include "esp_err.h"
#include "esp_heap_caps.h"
#include "esp_log.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "lvgl.h"

#define SIM_SCREEN_W 466
#define SIM_SCREEN_H 466
#define SIM_FRAME_PIXELS ((size_t)SIM_SCREEN_W * (size_t)SIM_SCREEN_H)
#define SIM_FRAME_BYTES (SIM_FRAME_PIXELS * sizeof(uint16_t))

/* 每一步推进的毫秒数；它不小于 LVGL 的刷新周期，所以每一步都会读一次触点并刷新一帧 */
#define SIM_STEP_MS 16u
/* 模拟时钟的起始值：真机启动到界面初始化完成本来就要好几秒，从 0 开始反而不真实 */
#define SIM_CLOCK_START_MS 10000u
/* 初始化后先推进这么久，再注入智能体清单（模拟连上中枢后收到智能体列表） */
#define SIM_BOOT_MS 200u
/* 注入智能体清单后再推进这么久才执行场景动作；两段合计约 800 毫秒 */
#define SIM_WARMUP_MS 600u
/* 场景动作之后默认的落定时间，让切页、滚动与过渡动画全部结束 */
#define SIM_SETTLE_MS 1200u
/* 传给滚动接口表示“滚到底”的超大值 */
#define SIM_SCROLL_TO_END 1000000

#ifndef UI_SIM_FW_VERSION
#define UI_SIM_FW_VERSION "0.3.0"
#endif

#define SIM_MAYBE_UNUSED __attribute__((unused))

/* ====================================================================== */
/* 一、模拟时钟、日志与崩溃提示                                              */
/* ====================================================================== */

static uint64_t s_now_ms = SIM_CLOCK_START_MS;
static bool s_verbose = false;
static const char *s_active_scene_name = "（尚未选定场景）";

uint64_t ui_sim_now_ms(void) {
    return s_now_ms;
}

/* 与 LVGL 节拍共用同一个模拟时钟，返回微秒 */
int64_t esp_timer_get_time(void) {
    return (int64_t)s_now_ms * 1000LL;
}

uint32_t esp_log_timestamp(void) {
    return (uint32_t)s_now_ms;
}

static uint32_t sim_lv_tick_cb(void) {
    return (uint32_t)s_now_ms;
}

void ui_sim_esp_log(esp_log_level_t level, const char *tag, const char *fmt, ...) {
    static const char *const k_level_names[] = {"无", "错误", "警告", "信息", "调试", "详细"};
    if (level <= ESP_LOG_NONE || level > ESP_LOG_VERBOSE) {
        return;
    }
    if (level > ESP_LOG_WARN && !s_verbose) {
        return;
    }
    fprintf(stderr, "[固件日志·%s] (%llu ms) %s: ", k_level_names[level],
            (unsigned long long)s_now_ms, tag ? tag : "?");
    va_list ap;
    va_start(ap, fmt);
    vfprintf(stderr, fmt, ap);
    va_end(ap);
    fputc('\n', stderr);
}

/* 致命错误：打印中文说明后以退出码 3 结束 */
static void sim_fatal(const char *fmt, ...) {
    fprintf(stderr, "[界面预览器] 错误（场景 %s）：", s_active_scene_name);
    va_list ap;
    va_start(ap, fmt);
    vfprintf(stderr, fmt, ap);
    va_end(ap);
    fputc('\n', stderr);
    exit(3);
}

static void sim_warn(const char *fmt, ...) {
    fprintf(stderr, "[界面预览器] 警告（场景 %s）：", s_active_scene_name);
    va_list ap;
    va_start(ap, fmt);
    vfprintf(stderr, fmt, ap);
    va_end(ap);
    fputc('\n', stderr);
}

/* 桩被调用时的跟踪输出，只在 --verbose 下打印 */
static void sim_stub_trace(const char *fmt, ...) {
    if (!s_verbose) {
        return;
    }
    fprintf(stderr, "[桩调用] (%llu ms) ", (unsigned long long)s_now_ms);
    va_list ap;
    va_start(ap, fmt);
    vfprintf(stderr, fmt, ap);
    va_end(ap);
    fputc('\n', stderr);
}

/* LVGL 日志回调：同一条日志只打印一次，其余折叠计数，避免每帧重复刷屏 */
#define SIM_LV_LOG_DEDUP_CAP 256u
static uint64_t s_lv_log_seen[SIM_LV_LOG_DEDUP_CAP];
static size_t s_lv_log_seen_count = 0;
static unsigned s_lv_warn_count = 0;
static unsigned s_lv_error_count = 0;
static unsigned s_lv_folded_count = 0;

static void sim_lv_log_cb(lv_log_level_t level, const char *buf) {
    if (!buf) {
        return;
    }
    uint64_t hash = 1469598103934665603ULL;
    for (const unsigned char *p = (const unsigned char *)buf; *p; ++p) {
        hash = (hash ^ *p) * 1099511628211ULL;
    }
    for (size_t i = 0; i < s_lv_log_seen_count; ++i) {
        if (s_lv_log_seen[i] == hash) {
            s_lv_folded_count++;
            return;
        }
    }
    if (s_lv_log_seen_count < SIM_LV_LOG_DEDUP_CAP) {
        s_lv_log_seen[s_lv_log_seen_count++] = hash;
    }

    const char *level_name = "信息";
    if (level == LV_LOG_LEVEL_ERROR) {
        level_name = "错误";
        s_lv_error_count++;
    } else if (level == LV_LOG_LEVEL_WARN) {
        level_name = "警告";
        s_lv_warn_count++;
    } else if (level == LV_LOG_LEVEL_USER) {
        level_name = "用户";
    }

    /* 去掉 LVGL 自带的英文级别前缀，例如 "[Warn] " */
    const char *body = buf;
    if (body[0] == '[') {
        const char *close = strchr(body, ']');
        if (close) {
            body = close + 1;
            while (*body == ' ' || *body == '\t') {
                body++;
            }
        }
    }
    size_t len = strlen(body);
    while (len > 0 && (body[len - 1] == '\n' || body[len - 1] == '\r')) {
        len--;
    }
    fprintf(stderr, "[LVGL %s] (%llu ms) %.*s\n", level_name, (unsigned long long)s_now_ms,
            (int)len, body);
}

/* 崩溃提示：只使用异步信号安全的 write，打印后恢复默认处理并重新触发，保留原始退出状态 */
static void sim_crash_handler(int signo) {
    static const char k_abort_msg[] =
        "\n[界面预览器] 进程被中止：通常是 LVGL 断言失败、桩里的致命检查或界面源码调用了 abort，"
        "请看上方最后几行输出。出错场景：";
    static const char k_segv_msg[] =
        "\n[界面预览器] 发生非法内存访问：多半是界面源码或桩使用了空指针、已删除的对象或越界内存。"
        "出错场景：";
    const char *msg = (signo == SIGABRT) ? k_abort_msg : k_segv_msg;
    size_t msg_len = (signo == SIGABRT) ? sizeof(k_abort_msg) - 1u : sizeof(k_segv_msg) - 1u;
    ssize_t ignored = write(STDERR_FILENO, msg, msg_len);
    ignored = write(STDERR_FILENO, s_active_scene_name, strlen(s_active_scene_name));
    ignored = write(STDERR_FILENO, "\n", 1);
    (void)ignored;
    signal(signo, SIG_DFL);
    raise(signo);
}

static void sim_install_crash_handlers(void) {
    signal(SIGABRT, sim_crash_handler);
    signal(SIGSEGV, sim_crash_handler);
    signal(SIGBUS, sim_crash_handler);
    signal(SIGFPE, sim_crash_handler);
}

/* ====================================================================== */
/* 二、LVGL 显示与指针型输入设备                                             */
/* ====================================================================== */

static uint16_t *s_framebuf = NULL;
static uint16_t *s_canvas_buf = NULL;
static uint16_t *s_canvas_src_buf = NULL;
static lv_display_t *s_disp = NULL;
static lv_indev_t *s_indev = NULL;
static unsigned s_flush_count = 0;

/* 驱动设置的“模拟触点”，由输入设备的读取回调上报给 LVGL */
static struct {
    int32_t x;
    int32_t y;
    bool pressed;
} s_touch = {SIM_SCREEN_W / 2, SIM_SCREEN_H / 2, false};

/* 整屏缓冲就是最终帧缓冲，这里无需拷贝，直接通知 LVGL 刷新完成 */
static void sim_flush_cb(lv_display_t *disp, const lv_area_t *area, uint8_t *px_map) {
    (void)area;
    (void)px_map;
    s_flush_count++;
    lv_display_flush_ready(disp);
}

static void sim_indev_read_cb(lv_indev_t *indev, lv_indev_data_t *data) {
    (void)indev;
    data->point.x = s_touch.x;
    data->point.y = s_touch.y;
    data->state = s_touch.pressed ? LV_INDEV_STATE_PRESSED : LV_INDEV_STATE_RELEASED;
}

static void sim_display_create(void) {
    if (s_disp) {
        return;
    }
    s_framebuf = heap_caps_aligned_calloc(16u, 1u, SIM_FRAME_BYTES, MALLOC_CAP_SPIRAM);
    if (!s_framebuf) {
        sim_fatal("分配 %zu 字节帧缓冲失败", SIM_FRAME_BYTES);
    }
    s_disp = lv_display_create(SIM_SCREEN_W, SIM_SCREEN_H);
    if (!s_disp) {
        sim_fatal("创建 LVGL 显示对象失败");
    }
    lv_display_set_flush_cb(s_disp, sim_flush_cb);
    /* 整屏缓冲加整屏渲染：每次刷新都重绘完整一帧，帧缓冲里始终是一幅完整画面 */
    lv_display_set_buffers(s_disp, s_framebuf, NULL, (uint32_t)SIM_FRAME_BYTES,
                           LV_DISPLAY_RENDER_MODE_FULL);

    s_indev = lv_indev_create();
    if (!s_indev) {
        sim_fatal("创建 LVGL 输入设备失败");
    }
    lv_indev_set_type(s_indev, LV_INDEV_TYPE_POINTER);
    lv_indev_set_read_cb(s_indev, sim_indev_read_cb);
    lv_indev_set_display(s_indev, s_disp);
    /* 与真机板级初始化一致的滑动起手阈值与惯性参数，保证拖动跟手程度相同 */
    lv_indev_set_scroll_limit(s_indev, 6);
    lv_indev_set_scroll_throw(s_indev, 16);
}

/* 以下四个函数用来在场景里模拟触摸：按下、移动、松开，以及一次完整的点击 */
static void sim_touch_press(int32_t x, int32_t y) {
    s_touch.x = x;
    s_touch.y = y;
    s_touch.pressed = true;
}

static void sim_touch_move(int32_t x, int32_t y) {
    s_touch.x = x;
    s_touch.y = y;
}

SIM_MAYBE_UNUSED static void sim_touch_release(void) {
    s_touch.pressed = false;
}

/* ====================================================================== */
/* 三、板级接口与应用内部共享接口的桩实现                                     */
/*     头文件新增了声明而这里没有对应实现时，链接会报未定义符号，请在本部分补上      */
/* ====================================================================== */

/* ---------------- 桩的可变状态 ---------------- */

static int s_brightness_pct = 80;
static int s_volume_pct = 75;
static bool s_speaker_enabled = true;
static int s_mic_gain_db = 24;
static bool s_dnd_enabled = false;
static int s_sleep_sec = 300;
static bool s_lang_en = false;
static char s_avatar_pack[BOTBOD_AVATAR_PACK_MAX] = "starling-fluff";
static bool s_display_asleep = false;
static int s_display_lock_depth = 0;
static int s_avatar_read_depth = 0;
static uint8_t s_mood_state = 0;
static bool s_talking = false;
static float s_audio_level = 0.0f;
static int64_t s_last_activity_ms = (int64_t)SIM_CLOCK_START_MS;
static bool s_avatar_approval_active = false;
static int64_t s_avatar_happy_until_ms = 0;
static uint8_t s_avatar_combo_stage = 0;
static bool s_avatar_demo_mode = false;
static uint32_t s_qspi_mhz = 80u;
static bool s_trial_80mhz = false;
static unsigned s_restart_req_count = 0u;
static int32_t s_last_compose_shift_y = 0;
static uint32_t s_compose_shift_steps = 0u;
static int32_t s_compose_shift_max_jump = 0;
static uint16_t s_last_avatar_mini_scale_q8 = 256u;
static int32_t s_last_avatar_mini_cy = 233;
static uint32_t s_avatar_mini_steps = 0u;
static uint8_t s_last_sub_opa = 255u;
static int32_t s_last_sub_dy = 0;
static bool s_sub_opa_saw_mid = false;
static bool s_last_reply_chrome_vis = false;
static uint8_t s_last_reply_audio_q8 = 0u;
static uint8_t s_last_reply_chrome_opa = 255u;
static uint8_t s_last_reply_page_idx = 0u;
static uint8_t s_last_reply_page_cnt = 1u;
static uint32_t s_last_theme_accent_hex = 0xF4C430u;
static uint8_t s_last_voice_arc_opa = 0u;

static const char *const k_node_id = "bb-175c-a1b2c3";
static const char *const k_fw_version = UI_SIM_FW_VERSION;
static bool s_wifi_connected = true;
static bool s_ws_connected = true;
static bool s_provisioned = true;
static char s_hub_url[BOTBOD_HUB_URL_MAX] = "wss://hub.botbod.local:8080/bbp";
static bool s_softap_active = false;

/* 用内存里的键值表代替真机的 NVS 持久化存储 */
#define SIM_NVS_CAP 32u
static struct {
    bool used;
    char key[32];
    char val[BOTBOD_HUB_URL_MAX];
} s_nvs[SIM_NVS_CAP];

/* ---------------- board_hal.h：板级接口 ---------------- */

const botbod_board_info_t *botbod_board_info(void) {
    static const botbod_board_info_t k_info = {
        .board_id = "botbod-waveshare-s3-175c",
        .model_name = "Waveshare ESP32-S3-Touch-AMOLED-1.75C",
        .screen_w = SIM_SCREEN_W,
        .screen_h = SIM_SCREEN_H,
        .round_screen = true,
        .has_touch = true,
        .has_audio = true,
    };
    return &k_info;
}

esp_err_t botbod_board_init(void) {
    sim_display_create();
    return ESP_OK;
}

lv_display_t *botbod_board_display(void) {
    return s_disp;
}

/* 预览器单线程运行，显示锁永远能立即拿到；这里只统计嵌套深度，用来发现漏解锁 */
bool botbod_board_display_lock(uint32_t timeout_ms) {
    (void)timeout_ms;
    s_display_lock_depth++;
    return true;
}

void botbod_board_display_unlock(void) {
    if (s_display_lock_depth <= 0) {
        sim_warn("显示锁的解锁次数多于加锁次数，请检查界面源码里加锁与解锁是否成对");
        return;
    }
    s_display_lock_depth--;
}

esp_err_t botbod_board_set_brightness(int percent) {
    if (percent < 10) percent = 10;
    if (percent > 100) percent = 100;
    s_brightness_pct = percent;
    return ESP_OK;
}

int botbod_board_get_brightness(void) {
    return s_brightness_pct;
}

esp_err_t botbod_board_set_display_sleep(bool asleep) {
    if (s_display_asleep != asleep) {
        sim_stub_trace("屏幕%s", asleep ? "进入休眠" : "被唤醒");
    }
    s_display_asleep = asleep;
    return ESP_OK;
}

bool botbod_board_is_display_asleep(void) {
    return s_display_asleep;
}

/* 预览器不模拟实体按键，永远没有按键边沿事件 */
uint32_t botbod_board_poll_buttons(void) {
    return 0u;
}

esp_err_t botbod_board_audio_open(uint32_t sample_rate_hz) {
    sim_stub_trace("打开音频编解码器，采样率 %u Hz", (unsigned)sample_rate_hz);
    return ESP_OK;
}

/* 麦克风采集返回全零静音数据 */
int botbod_board_audio_read(int16_t *pcm_out, size_t max_samples) {
    if (!pcm_out || max_samples == 0) {
        return -1;
    }
    memset(pcm_out, 0, max_samples * sizeof(int16_t));
    return (int)max_samples;
}

int botbod_board_audio_probe_ambient(int16_t *pcm_out, size_t max_samples,
                                     float *out_rms, float *out_peak) {
    if (out_rms) *out_rms = 0.0f;
    if (out_peak) *out_peak = 0.0f;
    return botbod_board_audio_read(pcm_out, max_samples);
}

int botbod_board_audio_write(const int16_t *pcm_in, size_t sample_count) {
    if (!pcm_in || sample_count == 0) {
        return -1;
    }
    return (int)sample_count;
}

int botbod_board_audio_write_rate(const int16_t *pcm_in, size_t sample_count,
                                  uint32_t sample_rate_hz) {
    (void)sample_rate_hz;
    return botbod_board_audio_write(pcm_in, sample_count);
}

void botbod_board_set_volume(int percent) {
    if (percent < 0) percent = 0;
    if (percent > 100) percent = 100;
    s_volume_pct = percent;
}

int botbod_board_get_volume(void) {
    return s_volume_pct;
}

void botbod_board_set_speaker_enabled(bool enabled) {
    s_speaker_enabled = enabled;
}

bool botbod_board_get_speaker_enabled(void) {
    return s_speaker_enabled;
}

void botbod_board_set_mic_gain(int gain_db) {
    if (gain_db < 0) gain_db = 0;
    if (gain_db > 36) gain_db = 36;
    s_mic_gain_db = gain_db;
}

int botbod_board_get_mic_gain(void) {
    return s_mic_gain_db;
}

static bool s_mic_muted = false;

void botbod_board_set_mic_muted(bool muted) {
    s_mic_muted = muted;
}

bool botbod_board_get_mic_muted(void) {
    return s_mic_muted;
}

float botbod_board_get_audio_level(void) {
    return s_audio_level;
}

int64_t botbod_board_get_last_speaker_write_ms(void) {
    return -100000LL;
}

bool botbod_board_is_speaker_recent(int64_t window_ms) {
    (void)window_ms;
    return false;
}

void botbod_board_clear_speaker_recent(void) {
}

int botbod_board_audio_drain_rx(int16_t *pcm_scratch, size_t max_samples) {
    (void)pcm_scratch;
    (void)max_samples;
    return 0;
}

/* ---------------- botbod_app_shared.h：串口控制台 ---------------- */

void botbod_serial_console_start(void) {
    sim_stub_trace("启动串口控制台");
}

/* ---------------- botbod_app_shared.h：网络与 BBP-Lite 客户端 ---------------- */

void botbod_net_prepare_prov_early(void) {
}

void botbod_net_bbp_init(void) {
    sim_stub_trace("初始化网络与 BBP-Lite 客户端");
}

void botbod_net_send_approval_decision(const botbod_ui_approval_item_t *item, bool approve,
                                       bool timed_out, bool from_touch) {
    sim_stub_trace("上报审批裁决：审批号 %s，%s%s，来源 %s", item ? item->approval_id : "(空)",
                   approve ? "允许" : "拒绝", timed_out ? "（超时自动拒绝）" : "",
                   from_touch ? "触摸" : "按键或超时");
}

void botbod_net_send_approval_choice(const botbod_ui_approval_item_t *item, int option_index,
                                     bool timed_out, bool from_touch) {
    sim_stub_trace("上报多选项审批裁决：审批号 %s，选项=%d%s，来源 %s",
                   item ? item->approval_id : "(空)", option_index,
                   timed_out ? "（超时）" : "", from_touch ? "触摸" : "按键或超时");
}

void botbod_net_send_bot_switch(const char *target_bot_id) {
    sim_stub_trace("上报切换智能体：%s", target_bot_id ? target_bot_id : "(空)");
}

void botbod_net_notify_outfit_install_done(const char *outfit_id, bool ok,
                                           const char *current_outfit_id,
                                           const char *pack_id, uint32_t elapsed_ms,
                                           const char *err_msg) {
    sim_stub_trace("无线换装完成回执：outfit=%s ok=%d cur=%s pack=%s ms=%u err=%s",
                   outfit_id ? outfit_id : "-", ok ? 1 : 0,
                   current_outfit_id ? current_outfit_id : "-",
                   pack_id ? pack_id : "-", (unsigned)elapsed_ms,
                   err_msg ? err_msg : "");
}

void botbod_net_request_outfit_select(const char *outfit_id) {
    sim_stub_trace("圆屏请求无线换装：%s", outfit_id ? outfit_id : "(空)");
}

void botbod_net_request_wardrobe_auto(bool enabled) {
    sim_stub_trace("圆屏切换自动穿搭：%s", enabled ? "开启" : "关闭");
}

void botbod_net_request_wardrobe_effect(const char *effect_slug) {
    sim_stub_trace("圆屏切换氛围粒子：%s", effect_slug ? effect_slug : "none");
}

void botbod_net_report_lang(const char *bcp47_lang) {
    sim_stub_trace("圆屏向中枢同步语言：%s", bcp47_lang ? bcp47_lang : "");
}

void botbod_net_begin_voice_turn(void) {
    sim_stub_trace("开始语音回合");
}

void botbod_net_push_voice_pcm(const int16_t *pcm, size_t samples, bool eos) {
    (void)pcm;
    (void)samples;
    (void)eos;
}

void botbod_net_end_voice_turn(void) {
    sim_stub_trace("结束语音回合");
}

/* 与真机一致：清除令牌并断开中枢连接，中枢地址保留 */
void botbod_net_clear_pairing_and_reconnect(void) {
    sim_stub_trace("解除配对并清除令牌");
    s_provisioned = false;
    s_ws_connected = false;
}

/* 真机会延迟重启；预览器只记录请求，继续运行以便截取重启前的画面 */
void botbod_net_request_restart(void) {
    s_restart_req_count++;
    sim_stub_trace("请求重启设备（预览器忽略，累计=%u）", s_restart_req_count);
}

void botbod_net_kick_activate(void) {
    sim_stub_trace("触发重新激活");
}

bool botbod_net_is_wifi_connected(void) {
    return s_wifi_connected;
}

bool botbod_net_is_ws_connected(void) {
    return s_ws_connected;
}

bool botbod_net_is_voice_tx_busy(void) {
    return s_talking;
}

bool botbod_net_can_start_voice_session(void) {
    return false;
}

bool botbod_net_is_voice_session_active(void) {
    return false;
}

bool botbod_net_is_voice_session_open(void) {
    return false;
}

bool botbod_net_is_voice_session_echo_gated(void) {
    return false;
}

botbod_pwr_home_action_t botbod_net_decide_home_pwr_action(bool turn_talking, bool mic_muted) {
    (void)turn_talking;
    (void)mic_muted;
    return BOTBOD_PWR_ACT_NONE;
}

bool botbod_net_open_voice_session(void) {
    return false;
}

bool botbod_net_barge_in_voice_session(const char *reason) {
    (void)reason;
    return false;
}

void botbod_net_close_voice_session(const char *reason) {
    (void)reason;
}

bool botbod_net_voice_session_eval_uplink(bool *out_echo_gated) {
    if (out_echo_gated) {
        *out_echo_gated = false;
    }
    return false;
}

void botbod_net_voice_session_poll_timeout(void) {
}

bool botbod_net_handle_voice_serial_cmd(const char *line, char *reply_buf, size_t reply_cap) {
    (void)line;
    (void)reply_buf;
    (void)reply_cap;
    return false;
}

bool botbod_net_is_audio_rx_playing(void) {
    return false;
}

void botbod_net_stop_audio_playback(void) {
}

void botbod_net_stop_audio_with_receipt(bool by_user) {
    sim_stub_trace("停止下行音频播报 (by_user=%d)", by_user ? 1 : 0);
}

uint32_t botbod_net_get_audio_rx_buffered_ms(void) {
    return 0u;
}

uint32_t botbod_net_get_audio_prebuf_ms(void) {
    return BOTBOD_AUDIO_PREBUF_DEF_MS;
}

bool botbod_net_get_playout_progress(botbod_audio_playout_progress_t *out) {
    if (!out) {
        return false;
    }
    memset(out, 0, sizeof(*out));
    out->sample_rate_hz = 16000u;
    out->prebuf_ms = BOTBOD_AUDIO_PREBUF_DEF_MS;
    out->rebuf_ms = BOTBOD_AUDIO_REBUF_DEF_MS;
    out->short_eos_immediate = true;
    return true;
}

void botbod_net_send_proactive_notice_ack(const botbod_proactive_notice_t *notice,
                                          const char *ack_text) {
    sim_stub_trace("主动通知用户已阅确认 (notice=%s, job=%s, ack=%s)",
                   (notice && notice->notice_id[0]) ? notice->notice_id : "-",
                   (notice && notice->job_id[0]) ? notice->job_id : "-",
                   (ack_text && ack_text[0]) ? ack_text : "-");
}

bool botbod_net_is_provisioned(void) {
    return s_provisioned;
}

const char *botbod_net_get_node_id(void) {
    return k_node_id;
}

const char *botbod_net_get_fw_version(void) {
    return k_fw_version;
}

void botbod_net_get_hub_url(char *out, size_t cap) {
    if (!out || cap == 0) {
        return;
    }
    snprintf(out, cap, "%s", s_hub_url);
}

bool botbod_net_nvs_get_str(const char *key, char *out, size_t cap) {
    if (!key || !out || cap == 0) {
        return false;
    }
    for (size_t i = 0; i < SIM_NVS_CAP; ++i) {
        if (s_nvs[i].used && strcmp(s_nvs[i].key, key) == 0) {
            snprintf(out, cap, "%s", s_nvs[i].val);
            return true;
        }
    }
    out[0] = '\0';
    return false;
}

bool botbod_net_nvs_set_str(const char *key, const char *val) {
    if (!key || !val) {
        return false;
    }
    size_t slot = SIM_NVS_CAP;
    for (size_t i = 0; i < SIM_NVS_CAP; ++i) {
        if (s_nvs[i].used && strcmp(s_nvs[i].key, key) == 0) {
            slot = i;
            break;
        }
        if (!s_nvs[i].used && slot == SIM_NVS_CAP) {
            slot = i;
        }
    }
    if (slot == SIM_NVS_CAP) {
        return false;
    }
    s_nvs[slot].used = true;
    snprintf(s_nvs[slot].key, sizeof(s_nvs[slot].key), "%s", key);
    snprintf(s_nvs[slot].val, sizeof(s_nvs[slot].val), "%s", val);
    /* 与真机一致：写入中枢地址时同步刷新界面读取用的内存缓存 */
    if (strcmp(key, "bb_hub_url") == 0) {
        snprintf(s_hub_url, sizeof(s_hub_url), "%s", val);
    }
    return true;
}

bool botbod_net_nvs_get_int(const char *key, int default_val, int *out_val) {
    char buf[24] = "";
    if (!botbod_net_nvs_get_str(key, buf, sizeof(buf)) || buf[0] == '\0') {
        if (out_val) {
            *out_val = default_val;
        }
        return false;
    }
    if (out_val) {
        *out_val = atoi(buf);
    }
    return true;
}

bool botbod_net_nvs_set_int(const char *key, int val) {
    char buf[24];
    snprintf(buf, sizeof(buf), "%d", val);
    return botbod_net_nvs_set_str(key, buf);
}

/* ---------------- botbod_app_shared.h：mDNS 发现与 SoftAP 配网门户 ---------------- */

bool botbod_softap_discover_hub_mdns(char *out_url, size_t cap) {
    if (!out_url || cap == 0) {
        return false;
    }
    snprintf(out_url, cap, "http://192.168.50.88:8080");
    return true;
}

bool botbod_softap_portal_start(void) {
    sim_stub_trace("启动 SoftAP 配网门户");
    s_softap_active = true;
    return true;
}

void botbod_softap_portal_stop(void) {
    sim_stub_trace("关闭 SoftAP 配网门户");
    s_softap_active = false;
}

bool botbod_softap_portal_is_active(void) {
    return s_softap_active;
}

const char *botbod_softap_get_ssid(void) {
    return "BotBod-Setup-A1B2";
}

void botbod_softap_notify_wifi_got_ip(void) {
}

void botbod_softap_poll_auto_stop(void) {
}

/* ---------------- botbod_app_shared.h：形象引擎 ---------------- */

void botbod_avatar_init(const char *saved_pack_id) {
    if (saved_pack_id && saved_pack_id[0] != '\0') {
        snprintf(s_avatar_pack, sizeof(s_avatar_pack), "%s", saved_pack_id);
    } else {
        snprintf(s_avatar_pack, sizeof(s_avatar_pack), "starling-fluff");
    }
}

void botbod_avatar_prewarm_all_states(void) {
    sim_stub_trace("预热全部状态形象缓存");
}

/* 任何非空的形象包名都接受，这样界面源码新增形象包时不必改桩 */
bool botbod_avatar_set_pack(const char *pack_id) {
    if (!pack_id || pack_id[0] == '\0' || strlen(pack_id) >= sizeof(s_avatar_pack)) {
        return false;
    }
    snprintf(s_avatar_pack, sizeof(s_avatar_pack), "%s", pack_id);
    return true;
}

const char *botbod_avatar_get_pack(void) {
    return s_avatar_pack;
}

bool botbod_avatar_is_hd_ready(void) {
    return true;
}

bool botbod_avatar_is_3d_ready(void) {
    return true;
}

bool botbod_avatar_is_bbdv_ready(void) {
    return true;
}

const char *botbod_avatar_get_bbdv_pack_id(void) {
    return "bod-capsule-3d";
}

bool botbod_avatar_is_starling_60fps_active(void) {
    return false;
}

bool botbod_avatar_get_active_y_bounds(int32_t *out_y0, int32_t *out_y1) {
    if (out_y0) *out_y0 = 0;
    if (out_y1) *out_y1 = 465;
    return false;
}

bool botbod_avatar_get_track_state(botbod_avatar_track_state_t *out) {
    if (out) {
        memset(out, 0, sizeof(*out));
    }
    return false;
}

bool botbod_avatar_get_tap_fx_state(int16_t *out_x, int16_t *out_y,
                                    uint32_t *out_age_ms, uint8_t *out_combo_stage) {
    (void)out_x;
    (void)out_y;
    (void)out_age_ms;
    (void)out_combo_stage;
    return false;
}

void botbod_avatar_trigger_happy(void) {
    s_avatar_happy_until_ms = (int64_t)s_now_ms + 2200LL;
    sim_stub_trace("形象触发开心动作，持续到 %lld ms", (long long)s_avatar_happy_until_ms);
}

void botbod_avatar_trigger_tap(int16_t x, int16_t y) {
    s_avatar_combo_stage = (uint8_t)((s_avatar_combo_stage % 4u) + 1u);
    s_avatar_happy_until_ms = (int64_t)s_now_ms + 2200LL;
    sim_stub_trace("形象指尖魔法点按 (%d, %d) 连招第 %u 段", (int)x, (int)y,
                   (unsigned)s_avatar_combo_stage);
}

void botbod_avatar_trigger_pet(int16_t x, int16_t y, bool is_rub) {
    if (is_rub) {
        s_avatar_happy_until_ms = (int64_t)s_now_ms + 2400LL;
        sim_stub_trace("形象轻揉脸颊 (%d, %d)", (int)x, (int)y);
    } else {
        botbod_avatar_trigger_tap(x, y);
    }
}

bool botbod_avatar_trigger_startle(uint8_t reason) {
    sim_stub_trace("形象物理惊觉触发 reason=%u", (unsigned)reason);
    return true;
}

bool botbod_avatar_supports_sound_startle(void) {
    return false;
}

void botbod_avatar_trigger_flip_fx(void) {
    s_avatar_happy_until_ms = (int64_t)s_now_ms + 2400LL;
    sim_stub_trace("形象 180°/360° 翻转甩耳欢呼彩蛋");
}

void botbod_avatar_set_bench_active(bool active) {
    (void)active;
}

bool botbod_avatar_handle_serial_cmd(const char *line, char *reply_buf, size_t reply_cap) {
    (void)line;
    (void)reply_buf;
    (void)reply_cap;
    return false;
}

bool botbod_imu_init(void) {
    return false;
}

bool botbod_imu_is_ready(void) {
    return false;
}

void botbod_imu_set_sleep(bool asleep) {
    (void)asleep;
}

void botbod_imu_poll(void) {
}

bool botbod_imu_get_state(botbod_imu_state_t *out) {
    if (out) {
        memset(out, 0, sizeof(*out));
    }
    return false;
}

bool botbod_imu_handle_serial_cmd(const char *line, char *reply_buf, size_t reply_cap) {
    (void)line;
    (void)reply_buf;
    (void)reply_cap;
    return false;
}

uint8_t botbod_avatar_get_combo_stage(void) {
    return s_avatar_combo_stage;
}

void botbod_avatar_set_demo_mode(bool enabled) {
    s_avatar_demo_mode = enabled;
    sim_stub_trace("表情互动演示开关：%s", enabled ? "开" : "关");
}

bool botbod_avatar_is_demo_mode(void) {
    return s_avatar_demo_mode;
}

void botbod_avatar_set_approval(bool active) {
    s_avatar_approval_active = active;
    sim_stub_trace("形象审批状态：%s", s_avatar_approval_active ? "开" : "关");
}

void botbod_avatar_start_worker_core0(uint16_t *front_buf, uint16_t w, uint16_t h) {
    (void)front_buf;
    (void)w;
    (void)h;
}

bool botbod_avatar_is_worker_running(void) {
    return false;
}

void botbod_avatar_set_worker_paused(bool paused) {
    (void)paused;
}

bool botbod_avatar_lock_frame(uint32_t timeout_ms) {
    (void)timeout_ms;
    return true;
}

void botbod_avatar_unlock_frame(void) {
}

bool botbod_avatar_needs_frame_lock(void) {
    return false;
}

bool botbod_avatar_is_beam_chase_active(void) {
    return false;
}

uint32_t botbod_avatar_get_worker_stack_min(void) {
    return 0u;
}

void botbod_avatar_on_display_frame_done(void) {
}

void botbod_avatar_mark_display_read(const uint16_t *buf, bool reading) {
    (void)buf;
    if (reading) {
        s_avatar_read_depth++;
    } else {
        if (s_avatar_read_depth <= 0) {
            sim_warn("形象显示读锁释放次数多于加锁次数，请检查成对调用");
            return;
        }
        s_avatar_read_depth--;
    }
}

void botbod_avatar_update_display_read_y(const uint16_t *buf, uint32_t next_safe_y) {
    (void)buf;
    (void)next_safe_y;
}

bool botbod_avatar_acquire_latest_frame(uint16_t **out_front_buf,
                                        int *out_offset_y,
                                        botbod_avatar_rect_t *out_rects, size_t max_rects,
                                        size_t *out_rect_cnt, bool *out_full_redraw) {
    (void)out_rects;
    (void)max_rects;
    if (out_front_buf) *out_front_buf = NULL;
    if (out_offset_y) *out_offset_y = 0;
    if (out_rect_cnt) *out_rect_cnt = 0u;
    if (out_full_redraw) *out_full_redraw = false;
    return false;
}

bool botbod_avatar_acquire_latest_frame_q8(uint16_t **out_front_buf,
                                           int *out_offset_y_q8,
                                           botbod_avatar_rect_t *out_rects, size_t max_rects,
                                           size_t *out_rect_cnt, bool *out_full_redraw) {
    return botbod_avatar_acquire_latest_frame(out_front_buf, out_offset_y_q8,
                                              out_rects, max_rects, out_rect_cnt, out_full_redraw);
}

bool botbod_avatar_acquire_latest_frame_blend_q8(uint16_t **out_front_buf,
                                                 int *out_offset_y_q8,
                                                 uint16_t **out_blend_buf,
                                                 int *out_blend_offset_y_q8,
                                                 uint8_t *out_blend_w32,
                                                 botbod_avatar_rect_t *out_rects, size_t max_rects,
                                                 size_t *out_rect_cnt, bool *out_full_redraw) {
    if (out_blend_buf) *out_blend_buf = NULL;
    if (out_blend_offset_y_q8) *out_blend_offset_y_q8 = 0;
    if (out_blend_w32) *out_blend_w32 = 32u;
    return botbod_avatar_acquire_latest_frame_q8(out_front_buf, out_offset_y_q8,
                                                 out_rects, max_rects, out_rect_cnt, out_full_redraw);
}

void botbod_avatar_get_3d_stats(uint32_t *out_frames, uint32_t *out_avg_read_us,
                                uint32_t *out_avg_dec_us, uint32_t *out_total_bytes) {
    if (out_frames) *out_frames = 0u;
    if (out_avg_read_us) *out_avg_read_us = 0u;
    if (out_avg_dec_us) *out_avg_dec_us = 0u;
    if (out_total_bytes) *out_total_bytes = 0u;
}

/*
 * 形象渲染：预览器的画布内容在启动时从文件一次性读入，这里不改动画布，并报告“没有脏区”。
 * 输出参数的缺省取值与真机实现保持一致。
 */
void botbod_avatar_render_frame_dirty(uint16_t *dst_rgb565, uint16_t w, uint16_t h,
                                      uint32_t time_ms, uint8_t mood_state, float audio_level,
                                      bool speaking_live, int *out_offset_y, uint16_t *out_dx0,
                                      uint16_t *out_dy0, uint16_t *out_dx1, uint16_t *out_dy1,
                                      bool *out_dirty_valid, bool *out_full_redraw) {
    (void)dst_rgb565;
    (void)time_ms;
    (void)mood_state;
    (void)audio_level;
    (void)speaking_live;
    if (out_offset_y) *out_offset_y = 0;
    if (out_dx0) *out_dx0 = 0;
    if (out_dy0) *out_dy0 = 0;
    if (out_dx1) *out_dx1 = w;
    if (out_dy1) *out_dy1 = h;
    if (out_dirty_valid) *out_dirty_valid = false;
    if (out_full_redraw) *out_full_redraw = false;
}

void botbod_avatar_render_frame(uint16_t *dst_rgb565, uint16_t w, uint16_t h, uint32_t time_ms,
                                uint8_t mood_state, float audio_level, bool speaking_live,
                                int *out_offset_y) {
    botbod_avatar_render_frame_dirty(dst_rgb565, w, h, time_ms, mood_state, audio_level,
                                     speaking_live, out_offset_y, NULL, NULL, NULL, NULL, NULL,
                                     NULL);
}

size_t botbod_avatar_render_frame_dirty_rects(uint16_t *dst_rgb565, uint16_t w, uint16_t h,
                                              uint32_t time_ms, uint8_t mood_state,
                                              float audio_level, bool speaking_live,
                                              int *out_offset_y, botbod_avatar_rect_t *out_rects,
                                              size_t max_rects, bool *out_full_redraw) {
    (void)dst_rgb565;
    (void)w;
    (void)h;
    (void)time_ms;
    (void)mood_state;
    (void)audio_level;
    (void)speaking_live;
    (void)out_rects;
    (void)max_rects;
    if (out_offset_y) *out_offset_y = 0;
    if (out_full_redraw) *out_full_redraw = false;
    return 0u;
}

size_t botbod_avatar_render_frame_dirty_rects_q8(uint16_t *dst_rgb565, uint16_t w, uint16_t h,
                                                 uint32_t time_ms, uint8_t mood_state,
                                                 float audio_level, bool speaking_live,
                                                 int *out_offset_y_q8,
                                                 botbod_avatar_rect_t *out_rects,
                                                 size_t max_rects, bool *out_full_redraw) {
    return botbod_avatar_render_frame_dirty_rects(dst_rgb565, w, h, time_ms, mood_state,
                                                  audio_level, speaking_live, out_offset_y_q8,
                                                  out_rects, max_rects, out_full_redraw);
}

/* ---------------- botbod_app_shared.h：全局应用状态（语义照搬 main/app_main.c） ---------------- */

void botbod_app_set_mood(uint8_t mood_state) {
    s_mood_state = mood_state;
}

uint8_t botbod_app_get_mood(void) {
    return s_mood_state;
}

bool botbod_app_is_talking(void) {
    return s_talking;
}

void botbod_app_set_talking_from_ui(bool active) {
    s_talking = active;
    sim_stub_trace("界面控制监听状态：%s", active ? "开启" : "关闭");
}

void botbod_app_show_subtitle(const char *text) {
    botbod_ui_menu_set_subtitle(text);
}

bool botbod_app_get_clock_str(char *out, size_t cap) {
    if (!out || cap < 6u) {
        return false;
    }
    snprintf(out, cap, "08:53");
    return true;
}

void botbod_app_poke_activity(void) {
    s_last_activity_ms = (int64_t)s_now_ms;
    if (botbod_board_is_display_asleep()) {
        botbod_board_set_display_sleep(false);
    }
}

void botbod_app_set_sleep_sec(int sec) {
    if (sec < 0) sec = 0;
    if (sec > 3600) sec = 3600;
    s_sleep_sec = sec;
}

int botbod_app_get_sleep_sec(void) {
    return s_sleep_sec;
}

void botbod_app_apply_setting_brightness(int pct) {
    if (pct < 10) pct = 10;
    if (pct > 100) pct = 100;
    botbod_board_set_brightness(pct);
    botbod_net_nvs_set_int("bb_bright", pct);
    botbod_ui_menu_sync_settings();
}

void botbod_app_apply_setting_sleep(int sec) {
    if (sec < 0) sec = 0;
    if (sec > 3600) sec = 3600;
    botbod_app_set_sleep_sec(sec);
    botbod_net_nvs_set_int("bb_sleep", sec);
    botbod_app_poke_activity();
    botbod_ui_menu_sync_settings();
}

void botbod_app_apply_setting_volume(int pct) {
    if (pct < 0) pct = 0;
    if (pct > 100) pct = 100;
    botbod_board_set_volume(pct);
    botbod_net_nvs_set_int("bb_volume", pct);
    botbod_ui_menu_sync_settings();
}

void botbod_app_apply_setting_speaker(bool enabled) {
    botbod_board_set_speaker_enabled(enabled);
    botbod_net_nvs_set_int("bb_speaker", enabled ? 1 : 0);
    botbod_ui_menu_sync_settings();
}

void botbod_app_apply_setting_mic_gain(int db) {
    if (db < 0) db = 0;
    if (db > 36) db = 36;
    botbod_board_set_mic_gain(db);
    botbod_net_nvs_set_int("bb_mic_gain", db);
    botbod_ui_menu_sync_settings();
}

bool botbod_app_get_mic_muted(void) {
    return botbod_board_get_mic_muted();
}

void botbod_app_set_mic_muted(bool muted) {
    botbod_board_set_mic_muted(muted);
}

void botbod_app_apply_setting_mic_muted(bool muted) {
    botbod_app_set_mic_muted(muted);
    botbod_net_nvs_set_int("bb_mic_mute", muted ? 1 : 0);
    botbod_ui_menu_sync_settings();
}

void botbod_app_get_mic_gate_counters(uint32_t *out_capture_frames,
                                      uint32_t *out_ambient_probes,
                                      uint32_t *out_uplink_frames) {
    if (out_capture_frames) *out_capture_frames = 0u;
    if (out_ambient_probes) *out_ambient_probes = 0u;
    if (out_uplink_frames) *out_uplink_frames = 0u;
}

void botbod_net_clear_voice_tx_queue(void) {
}

bool botbod_app_apply_setting_avatar(const char *pack_id) {
    if (!botbod_avatar_set_pack(pack_id)) {
        return false;
    }
    botbod_net_nvs_set_str("bb_avatar", pack_id);
    botbod_ui_menu_sync_settings();
    return true;
}

bool botbod_app_get_dnd(void) {
    return s_dnd_enabled;
}

void botbod_app_set_dnd(bool enabled) {
    s_dnd_enabled = enabled;
}

void botbod_app_apply_setting_dnd(bool enabled) {
    botbod_app_set_dnd(enabled);
    botbod_net_nvs_set_int("bb_dnd", enabled ? 1 : 0);
    botbod_ui_menu_sync_settings();
}

const char *botbod_app_get_lang(void) {
    return botbod_i18n_get_code(botbod_i18n_get_lang());
}

bool botbod_app_set_lang(const char *lang) {
    botbod_lang_t parsed = BOTBOD_LANG_ZH_CN;
    if (!botbod_i18n_parse_code(lang, &parsed)) {
        return false;
    }
    s_lang_en = (parsed == BOTBOD_LANG_EN);
    botbod_i18n_set_lang(parsed);
    botbod_ui_set_lang_en(s_lang_en);
    return true;
}

/* 切换语言时必须同步界面核心状态机与可扩展多语言词典，确保全界面零残留 */
bool botbod_app_apply_setting_lang(const char *lang) {
    if (!botbod_app_set_lang(lang)) {
        return false;
    }
    botbod_net_nvs_set_str("bb_lang", botbod_app_get_lang());
    botbod_ui_menu_sync_settings();
    return true;
}

uint32_t botbod_app_get_input_stack_min(void) {
    return 2048u;
}

void botbod_app_get_sound_probe_stats(float *out_rms, float *out_peak, float *out_floor) {
    if (out_rms) *out_rms = 0.0f;
    if (out_peak) *out_peak = 0.0f;
    if (out_floor) *out_floor = 0.05f;
}

/* ---------------- botbod_disp.h：显示管线、性能遥测与串口扩展命令 ---------------- */

/*
 * 这一组桩故意不包含 botbod_disp.h，只按函数名提供实现。
 * 这个头文件属于真机的屏幕传输链路，接口还在频繁调整，还会带进一批屏幕驱动的平台类型；
 * 按名字提供桩，预览器就不受它参数类型变化的影响。代价是这里的签名不经编译器核对，
 * 所以这组桩一律不读写自己的参数；头文件新增或删除了函数，由构建脚本的桩覆盖核对来提示。
 */

/* 显示对象与输入设备就是预览器自己创建的那一套 */
esp_err_t botbod_disp_init(const void *cfg) {
    (void)cfg;
    sim_display_create();
    return ESP_OK;
}

lv_display_t *botbod_disp_get_display(void) {
    return s_disp;
}

lv_indev_t *botbod_disp_get_indev(void) {
    return s_indev;
}

/* 真机上板级的显示锁就是转调这一对函数，这里反过来与板级桩共用同一个计数 */
bool botbod_disp_lock(uint32_t timeout_ms) {
    (void)timeout_ms;
    return botbod_board_display_lock(0u);
}

void botbod_disp_unlock(void) {
    botbod_board_display_unlock();
}

void botbod_disp_wait_dma_idle(void) {
}

void botbod_disp_set_sleep(bool asleep) {
    (void)asleep;
}

uint32_t botbod_disp_get_qspi_mhz(void) {
    return s_qspi_mhz;
}

bool botbod_disp_is_trial_80mhz(void) {
    return s_trial_80mhz;
}

bool botbod_disp_is_near_te_blank(void) {
    return true;
}

bool botbod_disp_request_trial_80mhz(void) {
    sim_stub_trace("请求以 80 MHz 试运行重启（预览器仅记录标记）");
    (void)botbod_net_nvs_set_int("bb_qspi_mhz", 40);
    (void)botbod_net_nvs_set_int("bb_qspi_trial", 1);
    return true;
}

bool botbod_disp_confirm_80mhz(void) {
    if (s_qspi_mhz < 80u) {
        return false;
    }
    s_trial_80mhz = false;
    (void)botbod_net_nvs_set_int("bb_qspi_mhz", 80);
    (void)botbod_net_nvs_set_int("bb_qspi_trial", 0);
    sim_stub_trace("已确认保留 80 MHz 显示总线频率");
    return true;
}

bool botbod_disp_revert_40mhz(void) {
    s_trial_80mhz = false;
    s_qspi_mhz = 40u;
    (void)botbod_net_nvs_set_int("bb_qspi_mhz", 40);
    (void)botbod_net_nvs_set_int("bb_qspi_trial", 0);
    sim_stub_trace("已请求恢复 40 MHz 显示总线频率");
    return true;
}

/* 预览器没有真实的屏幕传输链路，遥测数据一律丢弃 */
void botbod_perf_init(const char *mode_name, uint32_t qspi_mhz) {
    (void)mode_name;
    (void)qspi_mhz;
}

void botbod_perf_reset(void) {
}

void botbod_perf_set_te_metrics(uint32_t period_us, uint32_t blank_us, uint32_t edge_count) {
    (void)period_us;
    (void)blank_us;
    (void)edge_count;
}

void botbod_perf_record_frame(uint32_t render_us, uint32_t swap_us, uint32_t te_wait_us,
                              uint32_t tx_us, uint32_t frame_bytes, bool fast_60hz,
                              bool tear_risk) {
    (void)render_us;
    (void)swap_us;
    (void)te_wait_us;
    (void)tx_us;
    (void)frame_bytes;
    (void)fast_60hz;
    (void)tear_risk;
}

/* 返回假表示“这条串口命令不归显示模块处理” */
bool botbod_disp_handle_serial_cmd(const char *line, char *reply_buf, size_t reply_cap) {
    (void)line;
    (void)reply_buf;
    (void)reply_cap;
    return false;
}

/* 预览器采用整屏同步直绘，位图合成器接口均留空并返回 false 让 LVGL 常规渲染 */
void botbod_disp_set_compositor(const void *fn) {
    (void)fn;
}

bool botbod_disp_is_psram_busy(void) {
    return false;
}

bool botbod_disp_is_xfade_active(void) {
    return false;
}

bool botbod_disp_is_flash_window_safe(void) {
    return true;
}

bool botbod_disp_is_flash_always_safe(void) {
    return true;
}

void botbod_disp_wake_lvgl(void) {
}

void botbod_disp_register_frame_timer(const void *timer) {
    (void)timer;
}

bool botbod_disp_snapshot_tile(const void *tile, void *dst_rgb565, int32_t w, int32_t h,
                               const void *extra_overlay) {
    (void)tile;
    (void)dst_rgb565;
    (void)w;
    (void)h;
    (void)extra_overlay;
    return false;
}

bool botbod_disp_snapshot_obj(const void *obj, void *dst_rgb565, int32_t max_w, int32_t max_h,
                              int32_t *out_x, int32_t *out_y, int32_t *out_w, int32_t *out_h) {
    (void)obj;
    (void)dst_rgb565;
    (void)max_w;
    (void)max_h;
    if (out_x) *out_x = 0;
    if (out_y) *out_y = 0;
    if (out_w) *out_w = 0;
    if (out_h) *out_h = 0;
    return false;
}

bool botbod_disp_snapshot_list_scroll(const void *list, void *dst_rgb565, int32_t w, int32_t max_h,
                                      int32_t *out_content_h) {
    (void)list;
    (void)dst_rgb565;
    (void)w;
    (void)max_h;
    if (out_content_h) *out_content_h = 0;
    return false;
}

bool botbod_disp_snapshot_modal_bg(const void *bg_tile, const void *home_canvas_buf,
                                   int32_t home_offset_y_q8, const void *arc_obj,
                                   const void *extra_overlay,
                                   void *dst_rgb565, int32_t w, int32_t h) {
    (void)bg_tile;
    (void)home_canvas_buf;
    (void)home_offset_y_q8;
    (void)arc_obj;
    (void)extra_overlay;
    (void)dst_rgb565;
    (void)w;
    (void)h;
    return false;
}

bool botbod_disp_present_home_blend_q8(const void *avatar_buf, int32_t offset_y_q8,
                                       const void *blend_buf, int32_t blend_offset_y_q8,
                                       uint8_t blend_w32,
                                       int32_t req_y0, int32_t req_y1,
                                       const void *pill_buf, int32_t pill_x, int32_t pill_y,
                                       int32_t pill_w, int32_t pill_h,
                                       const void *sub_buf, int32_t sub_x, int32_t sub_y,
                                       int32_t sub_w, int32_t sub_h) {
    (void)avatar_buf;
    (void)offset_y_q8;
    (void)blend_buf;
    (void)blend_offset_y_q8;
    (void)blend_w32;
    (void)req_y0;
    (void)req_y1;
    (void)pill_buf;
    (void)pill_x;
    (void)pill_y;
    (void)pill_w;
    (void)pill_h;
    (void)sub_buf;
    (void)sub_x;
    (void)sub_y;
    (void)sub_w;
    (void)sub_h;
    return false;
}

bool botbod_disp_present_home_q8(const void *avatar_buf, int32_t offset_y_q8,
                                 int32_t req_y0, int32_t req_y1,
                                 const void *pill_buf, int32_t pill_x, int32_t pill_y,
                                 int32_t pill_w, int32_t pill_h,
                                 const void *sub_buf, int32_t sub_x, int32_t sub_y,
                                 int32_t sub_w, int32_t sub_h) {
    (void)avatar_buf;
    (void)offset_y_q8;
    (void)req_y0;
    (void)req_y1;
    (void)pill_buf;
    (void)pill_x;
    (void)pill_y;
    (void)pill_w;
    (void)pill_h;
    (void)sub_buf;
    (void)sub_x;
    (void)sub_y;
    (void)sub_w;
    (void)sub_h;
    return false;
}

bool botbod_disp_present_home(const void *avatar_buf, int32_t offset_y,
                              int32_t req_y0, int32_t req_y1,
                              const void *pill_buf, int32_t pill_x, int32_t pill_y,
                              int32_t pill_w, int32_t pill_h,
                              const void *sub_buf, int32_t sub_x, int32_t sub_y,
                              int32_t sub_w, int32_t sub_h) {
    (void)avatar_buf;
    (void)offset_y;
    (void)req_y0;
    (void)req_y1;
    (void)pill_buf;
    (void)pill_x;
    (void)pill_y;
    (void)pill_w;
    (void)pill_h;
    (void)sub_buf;
    (void)sub_x;
    (void)sub_y;
    (void)sub_w;
    (void)sub_h;
    return false;
}

bool botbod_disp_present_bg_pill(const void *bg_buf,
                                 int32_t req_y0, int32_t req_y1,
                                 const void *pill_buf, int32_t pill_x, int32_t pill_y,
                                 int32_t pill_w, int32_t pill_h) {
    (void)bg_buf;
    (void)req_y0;
    (void)req_y1;
    (void)pill_buf;
    (void)pill_x;
    (void)pill_y;
    (void)pill_w;
    (void)pill_h;
    return false;
}

bool botbod_disp_present_modal(const void *bg_buf, const void *card_buf,
                               int32_t card_x, int32_t card_y,
                               int32_t card_w, int32_t card_h,
                               int32_t card_radius,
                               int32_t req_y0, int32_t req_y1) {
    (void)bg_buf;
    (void)card_buf;
    (void)card_x;
    (void)card_y;
    (void)card_w;
    (void)card_h;
    (void)card_radius;
    (void)req_y0;
    (void)req_y1;
    return false;
}

bool botbod_disp_present_modal_ex(const void *bg_buf, const void *card_buf,
                                  int32_t card_x, int32_t card_y,
                                  int32_t card_w, int32_t card_h,
                                  int32_t card_radius,
                                  uint8_t card_opa, uint8_t bg_dim_q8,
                                  int32_t req_y0, int32_t req_y1) {
    (void)bg_buf;
    (void)card_buf;
    (void)card_x;
    (void)card_y;
    (void)card_w;
    (void)card_h;
    (void)card_radius;
    (void)card_opa;
    (void)bg_dim_q8;
    (void)req_y0;
    (void)req_y1;
    return false;
}

bool botbod_disp_present_transition(const void *from_buf, const void *to_buf,
                                    int kind, uint8_t prog_q8) {
    (void)from_buf;
    (void)to_buf;
    (void)kind;
    (void)prog_q8;
    return false;
}

bool botbod_disp_present_swipe(const void *page_left, const void *page_right, int32_t split_x,
                               int32_t left_src_x, int32_t dot_page_idx, int32_t dot_frac_q8) {
    (void)page_left;
    (void)page_right;
    (void)split_x;
    (void)left_src_x;
    (void)dot_page_idx;
    (void)dot_frac_q8;
    return false;
}

bool botbod_disp_present_list(const void *strip_buf, int32_t strip_w, int32_t strip_h,
                              int32_t dst_x0, int32_t scroll_y, int32_t dot_page_idx) {
    (void)strip_buf;
    (void)strip_w;
    (void)strip_h;
    (void)dst_x0;
    (void)scroll_y;
    (void)dot_page_idx;
    return false;
}

void botbod_disp_set_comp_pill_overlay(const void *pill_buf,
                                       int32_t pill_x, int32_t pill_y,
                                       int32_t pill_w, int32_t pill_h) {
    (void)pill_buf;
    (void)pill_x;
    (void)pill_y;
    (void)pill_w;
    (void)pill_h;
}

void botbod_disp_set_home_voice_arc(const void *argb8888,
                                    int32_t x, int32_t y,
                                    int32_t w, int32_t h,
                                    uint8_t opa,
                                    const uint8_t *row_x0,
                                    const uint8_t *row_x1) {
    (void)argb8888;
    (void)x;
    (void)y;
    (void)w;
    (void)h;
    s_last_voice_arc_opa = opa;
    (void)row_x0;
    (void)row_x1;
}

void botbod_disp_set_theme_accent(uint32_t hex_rgb) {
    s_last_theme_accent_hex = hex_rgb & 0xFFFFFFu;
}

void botbod_disp_set_home_sub_mode(uint8_t mode) {
    (void)mode;
}

void botbod_disp_set_home_sub_opa(uint8_t opa) {
    s_last_sub_opa = opa;
    if (opa > 0u && opa < 255u) {
        s_sub_opa_saw_mid = true;
    }
}

void botbod_disp_set_home_sub_dy(int32_t dy) {
    s_last_sub_dy = dy;
}

void botbod_disp_set_home_compose_shift(int32_t shift_y) {
    int32_t diff = shift_y - s_last_compose_shift_y;
    if (diff < 0) diff = -diff;
    if (diff > 0) {
        s_compose_shift_steps++;
        if (diff > s_compose_shift_max_jump) {
            s_compose_shift_max_jump = diff;
        }
    }
    s_last_compose_shift_y = shift_y;
}

void botbod_disp_set_home_avatar_mini(uint16_t scale_q8, int32_t center_y) {
    if (scale_q8 != s_last_avatar_mini_scale_q8 || center_y != s_last_avatar_mini_cy) {
        s_avatar_mini_steps++;
    }
    s_last_avatar_mini_scale_q8 = scale_q8;
    s_last_avatar_mini_cy = center_y;
}

void botbod_disp_set_home_reply_chrome(bool visible, uint8_t audio_lvl_q8) {
    s_last_reply_chrome_vis = visible;
    s_last_reply_audio_q8 = audio_lvl_q8;
}

void botbod_disp_set_home_reply_chrome_opa(uint8_t opa) {
    s_last_reply_chrome_opa = opa;
}

void botbod_disp_set_home_reply_pages(uint8_t page_idx, uint8_t page_count) {
    s_last_reply_page_idx = page_idx;
    s_last_reply_page_cnt = page_count;
}

/* ====================================================================== */
/* 四、时间推进、切页与滚动                                                  */
/* ====================================================================== */

/*
 * 真机上由独立任务承担的两件事在这里按 25 毫秒周期顺带执行，保证长时间推进时行为一致：
 * 审批超时后自动按拒绝上报，以及空闲超时后自动熄屏。实体按键不在模拟范围内。
 */
static void sim_app_task_step(void) {
    static uint64_t s_last_step_ms = 0;
    static botbod_ui_approval_item_t s_expired[BOTBOD_APPROVAL_QUEUE_CAP];
    if (s_now_ms - s_last_step_ms < 25u) {
        return;
    }
    s_last_step_ms = s_now_ms;

    size_t expired_n = botbod_ui_expire_timeouts(s_now_ms, s_expired, BOTBOD_APPROVAL_QUEUE_CAP);
    for (size_t i = 0; i < expired_n && i < BOTBOD_APPROVAL_QUEUE_CAP; ++i) {
        botbod_net_send_approval_decision(&s_expired[i], false, true, false);
    }

    int sleep_s = botbod_app_get_sleep_sec();
    if (sleep_s > 0 && !s_talking && !botbod_ui_has_approval() && !botbod_disp_is_trial_80mhz()) {
        int64_t idle_ms = (int64_t)s_now_ms - s_last_activity_ms;
        if (idle_ms >= (int64_t)sleep_s * 1000LL && !botbod_board_is_display_asleep()) {
            botbod_board_set_display_sleep(true);
        }
    }
}

/* 推进时间：模拟时钟每次加 16 毫秒并调用一次 lv_timer_handler */
static void sim_advance(uint32_t duration_ms) {
    uint32_t steps = (duration_ms + SIM_STEP_MS - 1u) / SIM_STEP_MS;
    for (uint32_t i = 0; i < steps; ++i) {
        s_now_ms += SIM_STEP_MS;
        sim_app_task_step();
        lv_timer_handler();
    }
}

/* 一次完整的点击：按下约 50 毫秒后松开，供新增场景使用 */
SIM_MAYBE_UNUSED static void sim_touch_tap(int32_t x, int32_t y) {
    sim_touch_press(x, y);
    sim_advance(SIM_STEP_MS * 3u);
    sim_touch_release();
    sim_advance(SIM_STEP_MS * 3u);
}

/* 从一点匀速拖到另一点；release_at_end 为假时手指停在终点不松开，用来截取拖动中间帧 */
static void sim_touch_drag(int32_t x0, int32_t y0, int32_t x1, int32_t y1, int steps,
                           bool release_at_end) {
    if (steps < 1) {
        steps = 1;
    }
    sim_touch_press(x0, y0);
    sim_advance(SIM_STEP_MS * 2u);
    for (int i = 1; i <= steps; ++i) {
        sim_touch_move(x0 + (x1 - x0) * i / steps, y0 + (y1 - y0) * i / steps);
        sim_advance(SIM_STEP_MS);
    }
    if (release_at_end) {
        sim_touch_release();
        sim_advance(SIM_STEP_MS * 2u);
    }
}

#ifdef BOTBOD_UI_HAS_DEBUG_API

/*
 * 界面源码提供了调试接口：切页与滚动全部交给它，不再依赖 LVGL 对象树的具体结构。
 * 这里按约定把原型再声明一遍，界面源码的实现若与约定不符，编译器会直接报类型冲突。
 */
void botbod_ui_menu_debug_goto_page(int page_index, bool animated);
void botbod_ui_menu_debug_scroll_to(int page_index, int scroll_y, bool animated);
void botbod_ui_menu_debug_open_view(const char *view_name);
void botbod_ui_menu_debug_set_theme(int theme_idx);

static void sim_goto_page(int page_index, bool animated) {
    botbod_ui_menu_debug_goto_page(page_index, animated);
}

static void sim_scroll_page_to(int page_index, int32_t scroll_y, bool animated) {
    botbod_ui_menu_debug_scroll_to(page_index, (int)scroll_y, animated);
}

/* 在整棵对象树里找出当前可见对象中最大的纵向滚动量 */
static int32_t sim_max_visible_scroll_y(lv_obj_t *obj) {
    if (!obj) {
        return 0;
    }
    int32_t best = lv_obj_is_visible(obj) ? lv_obj_get_scroll_y(obj) : 0;
    uint32_t child_count = lv_obj_get_child_count(obj);
    for (uint32_t i = 0; i < child_count; ++i) {
        int32_t sub = sim_max_visible_scroll_y(lv_obj_get_child(obj, (int32_t)i));
        if (sub > best) {
            best = sub;
        }
    }
    return best;
}

/* 先滚到底，再读出实际滚动量，得到这一页最多能滚多少像素 */
static SIM_MAYBE_UNUSED int32_t sim_page_scroll_max(int page_index) {
    sim_scroll_page_to(page_index, SIM_SCROLL_TO_END, false);
    sim_advance(SIM_STEP_MS * 2u);
    return sim_max_visible_scroll_y(lv_screen_active());
}

#else /* 没有调试接口：回退到通用的 LVGL 对象树做法 */

static lv_obj_t *sim_find_obj_of_class(lv_obj_t *root, const lv_obj_class_t *cls) {
    if (!root) {
        return NULL;
    }
    uint32_t child_count = lv_obj_get_child_count(root);
    for (uint32_t i = 0; i < child_count; ++i) {
        lv_obj_t *child = lv_obj_get_child(root, (int32_t)i);
        if (lv_obj_check_type(child, cls)) {
            return child;
        }
    }
    for (uint32_t i = 0; i < child_count; ++i) {
        lv_obj_t *found = sim_find_obj_of_class(lv_obj_get_child(root, (int32_t)i), cls);
        if (found) {
            return found;
        }
    }
    return NULL;
}

/* 约定：当前屏幕的第 0 个子对象就是 tileview；不符合时再在整棵树里找第一个 tileview */
static lv_obj_t *sim_find_tileview(void) {
    lv_obj_t *scr = lv_screen_active();
    lv_obj_t *first = lv_obj_get_child(scr, 0);
    if (first && lv_obj_check_type(first, &lv_tileview_class)) {
        return first;
    }
    lv_obj_t *found = sim_find_obj_of_class(scr, &lv_tileview_class);
    if (!found) {
        sim_fatal("在当前屏幕上找不到 tileview，无法切页。界面结构若已改变，请在 "
                  "botbod_app_shared.h 里定义 BOTBOD_UI_HAS_DEBUG_API 并提供调试接口");
    }
    return found;
}

/* 取第 page_index 页对应的 tile：优先按横向位置匹配，匹配不到再按创建顺序取 */
static lv_obj_t *sim_tile_at(lv_obj_t *tileview, int page_index) {
    lv_obj_update_layout(tileview);
    int32_t page_w = lv_obj_get_content_width(tileview);
    uint32_t child_count = lv_obj_get_child_count(tileview);
    for (uint32_t i = 0; i < child_count; ++i) {
        lv_obj_t *child = lv_obj_get_child(tileview, (int32_t)i);
        if (lv_obj_check_type(child, &lv_tileview_tile_class) &&
            lv_obj_get_x(child) == page_index * page_w && lv_obj_get_y(child) == 0) {
            return child;
        }
    }
    return lv_obj_get_child(tileview, page_index);
}

static void sim_goto_page(int page_index, bool animated) {
    lv_obj_t *tileview = sim_find_tileview();
    lv_obj_t *tile = sim_tile_at(tileview, page_index);
    if (!tile) {
        sim_fatal("tileview 里没有第 %d 页", page_index);
    }
    lv_tileview_set_tile_by_index(tileview, (uint32_t)page_index, 0,
                                  animated ? LV_ANIM_ON : LV_ANIM_OFF);
    if (lv_tileview_get_tile_active(tileview) != tile) {
        sim_fatal("切换到第 %d 页失败：tileview 的当前页没有变化", page_index);
    }
}

static lv_obj_t *sim_find_scrolled_obj(lv_obj_t *root) {
    if (!root) {
        return NULL;
    }
    uint32_t child_count = lv_obj_get_child_count(root);
    for (uint32_t i = 0; i < child_count; ++i) {
        lv_obj_t *child = lv_obj_get_child(root, (int32_t)i);
        if (lv_obj_has_flag(child, LV_OBJ_FLAG_SCROLLABLE) &&
            (lv_obj_get_scroll_top(child) + lv_obj_get_scroll_bottom(child)) > 0) {
            return child;
        }
        lv_obj_t *found = sim_find_scrolled_obj(child);
        if (found) {
            return found;
        }
    }
    return NULL;
}

/*
 * 取某一页的纵向列表。约定：tile 的第 0 个子对象就是可纵向滚动的列表；
 * 不符合时退而在这个 tile 里找第一个内容确实超出自身高度的可滚动对象。
 */
static lv_obj_t *sim_page_list(int page_index) {
    lv_obj_t *tile = sim_tile_at(sim_find_tileview(), page_index);
    if (!tile) {
        return NULL;
    }
    lv_obj_update_layout(tile);
    lv_obj_t *first = lv_obj_get_child(tile, 0);
    if (first && lv_obj_has_flag(first, LV_OBJ_FLAG_SCROLLABLE) &&
        (lv_obj_get_scroll_dir(first) & LV_DIR_VER) != 0) {
        return first;
    }
    return sim_find_scrolled_obj(tile);
}

static void sim_scroll_page_to(int page_index, int32_t scroll_y, bool animated) {
    lv_obj_t *list = sim_page_list(page_index);
    if (!list) {
        sim_warn("第 %d 页里找不到可纵向滚动的列表，本次滚动被忽略", page_index);
        return;
    }
    /* 超出范围的目标位置会被 LVGL 自动限制在可滚动范围内，所以传超大值就是滚到底 */
    lv_obj_scroll_to_y(list, scroll_y, animated ? LV_ANIM_ON : LV_ANIM_OFF);
}

/* 先滚到底，再读出实际滚动量，得到这一页最多能滚多少像素 */
static SIM_MAYBE_UNUSED int32_t sim_page_scroll_max(int page_index) {
    sim_scroll_page_to(page_index, SIM_SCROLL_TO_END, false);
    sim_advance(SIM_STEP_MS * 2u);
    lv_obj_t *list = sim_page_list(page_index);
    return list ? lv_obj_get_scroll_y(list) : 0;
}

#endif /* BOTBOD_UI_HAS_DEBUG_API */

/* ====================================================================== */
/* 五、场景表与场景动作                                                      */
/* ====================================================================== */

/* 页序号：0 主页，1 设置，2 智能体与设备 */
#define SIM_PAGE_HOME 0
#define SIM_PAGE_SETTINGS 1
#define SIM_PAGE_BOTS 2

/*
 * 注入的文案只使用界面字库已经收录的字。字库目前只有几百个汉字，
 * 随手写的名字很容易缺字并显示成占位方框；截帧前的缺字检查会把这种情况报出来。
 */
static void sim_inject_bot_list(void) {
    static const struct {
        const char *id;
        const char *name_zh;
        const char *name_en;
    } k_bots[] = {
        {"code-helper", "代码助手", "Code Helper"},
        {"starling", "小椋", "Starling"},
        {"planner", "日程助手", "Planner"},
        {"translator", "翻译助手", "Translator"},
    };
    enum { BOT_N = (int)(sizeof(k_bots) / sizeof(k_bots[0])) };
    static botbod_ui_bot_entry_t entries[BOT_N];
    memset(entries, 0, sizeof(entries));
    for (int i = 0; i < BOT_N; ++i) {
        snprintf(entries[i].id, sizeof(entries[i].id), "%s", k_bots[i].id);
        snprintf(entries[i].display_name, sizeof(entries[i].display_name), "%s",
                 s_lang_en ? k_bots[i].name_en : k_bots[i].name_zh);
    }
    /* 把第二个智能体设为活跃，列表页上能看出“活跃项高亮”确实跟着数据走而不是固定高亮首项 */
    if (!botbod_ui_update_bots(entries, (size_t)BOT_N, "starling")) {
        sim_warn("注入智能体清单失败：botbod_ui_update_bots 返回假");
    }
}

static void scene_none(void) {
}

static void scene_home_toast(void) {
    botbod_ui_show_toast(bb_tr(BB_STR_TOAST_SPEAKER_OFF));
}

/* 主页按住物理按键说话态（Muse Charm 风格）：全屏零文字 + 右上角贴弧磨砂声波与麦克风小圆胶囊 */
static void scene_home_ptt_listen(void) {
    s_mood_state = 1u;
    s_talking = true;
    s_audio_level = 0.72f;
}

/* 主页真实语音回复与对话气泡叠加（22px 锐利大字 + 柔冷白气泡 + 底部微缩小精灵 + 顶部呼吸柔光晕） */
static void scene_home_voice_sub(void) {
    s_mood_state = 3u;
    s_talking = false;
    s_audio_level = 0.65f;
    botbod_app_show_subtitle(
        s_lang_en
            ? "Production database backup looks healthy and all services are running smoothly."
            : "已检查生产数据库备份状态，服务运行正常，等待指令。");
}

/* 晴空蓝主题语音回复态（对标官方实拍图同款柔青极光辉光 + 柔冷白大字气泡 + 底部完整微缩小精灵） */
static void scene_home_voice_sub_sky(void) {
    botbod_ui_menu_debug_set_theme(2);
    s_mood_state = 3u;
    s_talking = false;
    s_audio_level = 0.70f;
    botbod_app_show_subtitle(
        s_lang_en
            ? "Partly cloudy turning sunny at 26°C today. No umbrella needed, have a lovely day!"
            : "今天深圳多云转晴，气温二十六度，出门不用带伞，祝你一天顺利。");
}

/* 未连 Wi-Fi 且开启 SoftAP 配网：验证第 3 页状态卡完整清晰显示配网热点名与 192.168.4.1 */
static void scene_bots_softap(void) {
    s_wifi_connected = false;
    s_ws_connected = false;
    s_provisioned = false;
    s_softap_active = true;
    sim_goto_page(SIM_PAGE_BOTS, false);
    sim_advance(1600u);
    sim_scroll_page_to(SIM_PAGE_BOTS, SIM_SCROLL_TO_END, false);
}

static void scene_settings(void) {
    sim_goto_page(SIM_PAGE_SETTINGS, false);
}

static void scene_settings_mid(void) {
    botbod_ui_menu_debug_open_view("settings_display");
    sim_advance(SIM_STEP_MS * 4u);
    sim_scroll_page_to(SIM_PAGE_SETTINGS, SIM_SCROLL_TO_END, false);
}

static void scene_settings_end(void) {
    botbod_ui_menu_debug_open_view("settings_personal");
    sim_advance(SIM_STEP_MS * 4u);
}

static void scene_settings_conn(void) {
    botbod_ui_menu_debug_open_view("settings_conn");
}

static void scene_settings_display(void) {
    botbod_ui_menu_debug_open_view("settings_display");
}

/* 0%~10% 极低值滑块：核验 48px 最小前景胶囊底座不隐身左端图标 */
static void scene_settings_low_slider(void) {
    botbod_app_apply_setting_brightness(10);
    botbod_app_apply_setting_volume(0);
    botbod_app_apply_setting_mic_gain(0);
    botbod_ui_menu_debug_open_view("settings_display");
}

/* 二级个性化子页并切换至紫罗兰主题：核验居中放大曲面色轮零反缩芯与全链路变色 */
static void scene_settings_personal(void) {
    botbod_ui_menu_debug_set_theme(1);
    botbod_ui_menu_debug_open_view("settings_personal");
}

/* 二级设备子页：核验主题色实心垃圾桶重置图标与纯白标题 */
static void scene_settings_device(void) {
    botbod_ui_menu_debug_open_view("settings_device");
}

/* 三级衣橱穿搭设置子页：核验中枢同步的全身套装列表、AI 定制进度与自动穿搭开关 */
static void scene_settings_wardrobe(void) {
    static const botbod_wardrobe_outfit_entry_t k_sim_outfits[5] = {
        {"default", "原版默认", "Original", 0xE7D6BCu, true, false},
        {"french_mime", "法式默剧装", "French Mime", 0x9F2B42u, true, false},
        {"raincoat", "亮黄小雨衣", "Sunny Raincoat", 0xEAB308u, true, false},
        {"pajamas", "星空连体睡衣", "Starry Pajamas", 0x60A5FAu, true, false},
        {"custom_astronaut", "宇航员太空服", "Astronaut Suit", 0x38BDF8u, false, true},
    };
    botbod_wardrobe_set_installed_outfit("french_mime", "法式默剧装", false);
    botbod_wardrobe_sync_catalog(k_sim_outfits, 5u,
                                 "定制中 · 宇航员太空服 65%",
                                 "Crafting · Astronaut 65%",
                                 true);
    (void)botbod_wardrobe_set_effect(BOTBOD_WD_FX_SPARKLES, false, false);
    botbod_ui_menu_sync_settings();
    botbod_ui_menu_debug_open_view("settings_wardrobe");
}

/* 魔法星光变身转场帧 1：无线换装编织中（双螺旋流光织带 + 外缘星辉进度弧 + 绕身星芒） */
static void scene_wardrobe_transform_weave(void) {
    botbod_wardrobe_transform_begin("法式默剧装", s_now_ms);
    botbod_wardrobe_transform_set_progress(64u, s_now_ms);
}

/* 魔法星光变身转场帧 2：校验通过瞬间星芒绽放 + 法式默剧装全新亮相 */
static void scene_wardrobe_transform_burst(void) {
    botbod_wardrobe_set_installed_outfit("french_mime", "法式默剧装", false);
    botbod_wardrobe_transform_trigger_burst(s_now_ms);
}

/* 全身实穿 + 极简程序化氛围粒子 1：亮黄连帽小雨衣 + 细雨微粒 */
static void scene_wardrobe_raincoat_rain(void) {
    botbod_wardrobe_set_installed_outfit("raincoat", "亮黄小雨衣", false);
    (void)botbod_wardrobe_set_effect(BOTBOD_WD_FX_RAIN, false, false);
}

/* 全身实穿 + 极简程序化氛围粒子 2：雾蓝星空连体睡衣 + 星光粒子 */
static void scene_wardrobe_pajamas_stars(void) {
    botbod_wardrobe_set_installed_outfit("pajamas", "星空连体睡衣", false);
    (void)botbod_wardrobe_set_effect(BOTBOD_WD_FX_SPARKLES, false, false);
}

/* P2-1 主页上滑快捷控制面板（默认琥珀金） */
static void scene_shortcuts(void) {
    botbod_ui_menu_debug_open_view("shortcuts");
}

/* P2-1 晴空蓝主题快捷控制面板（验证异形按钮主题热联动） */
static void scene_shortcuts_sky(void) {
    botbod_ui_menu_debug_set_theme(2);
    botbod_ui_menu_debug_open_view("shortcuts");
}

/* P2-2 主页下滑历史对话页（浅冰白超大圆角黑字气泡堆叠） */
static void scene_past_chats(void) {
    if (s_lang_en) {
        botbod_ui_menu_record_chat(true, "What is on my schedule for tonight?");
        botbod_ui_menu_record_chat(false, "Design review at 19:30, and release check at 21:00.");
        botbod_ui_menu_record_chat(true, "Remind me ten minutes before the 21:00 check.");
        botbod_ui_menu_record_chat(false, "Reminder set for 20:50. I will announce it by voice.");
    } else {
        botbod_ui_menu_record_chat(true, "帮我看一下今天晚上的日程安排");
        botbod_ui_menu_record_chat(false, "今晚 19:30 有项目评审会议，21:00 有代码发布检查。");
        botbod_ui_menu_record_chat(true, "把 21:00 的检查提前十分钟提醒我");
        botbod_ui_menu_record_chat(false, "已为你设置 20:50 提醒，届时会通过语音播报通知你。");
    }
    botbod_ui_menu_debug_open_view("chats");
}

/* P2-3 主页思考态底部无框纯白短词 */
static void scene_home_thinking(void) {
    s_mood_state = 2u;
    s_talking = false;
    s_audio_level = 0.0f;
}

/* P1-2 主页声波静默点阵与静音斜杠麦克风态 */
static void scene_home_voice_muted(void) {
    s_mood_state = 1u;
    s_talking = true;
    s_audio_level = 0.0f;
    botbod_ui_menu_debug_open_view("voice_muted");
}

/* P1-1 长中英混排多页回复气泡（第 1 页）：验证 22px 自然语义分页、底部小精灵托底与顶部多页指示点 */
static void scene_home_voice_long(void) {
    s_mood_state = 3u;
    s_talking = false;
    s_audio_level = 0.58f;
    botbod_app_show_subtitle(
        s_lang_en
            ? "ESP32-S3 QSPI 80 MHz passed full 60 FPS verification with zero tearing. Cloud hub is online and ready whenever you want to chat or swap outfits."
            : "ESP32-S3 QSPI 80 MHz 已完成 60 FPS 全链路验证，所有模块状态正常。云端独立中枢已稳连上线，接下来你可以随时语音提问或一键换装。");
}

/* P1-1 长回复气泡自动/点击翻页后第 2 页预览：验证第 2 枚页码胶囊亮显与页间平滑过渡 */
static void scene_home_voice_long_p2(void) {
    botbod_ui_menu_debug_set_theme(2);
    s_mood_state = 3u;
    s_talking = false;
    s_audio_level = 0.62f;
    botbod_app_show_subtitle(
        "ESP32-S3 QSPI 80 MHz 已完成 60 FPS 全链路验证，所有模块状态正常。云端独立中枢已稳连上线，接下来你可以随时语音提问或一键换装。");
    sim_advance(460u);
    sim_touch_tap(233, 170);
}

/* P2-5A 全主题色录音笔记卡（录制进行态） */
static void scene_voice_notes(void) {
    s_talking = true;
    s_audio_level = 0.62f;
    botbod_ui_menu_debug_open_view("notes_rec");
}

/* P2-5B 官方同款电源重启滑动确认条 */
static void scene_slide_reboot(void) {
    botbod_ui_menu_debug_open_view("slide_reboot");
}

/* P2-5B 官方同款重置设备滑动确认条 */
static void scene_slide_reset(void) {
    botbod_ui_menu_debug_open_view("slide_reset");
}

/* 高频中文长对话 + UTF-8 截断与 Emoji 清洗回归场景（覆盖北京/上海/深圳/云/伞/咖啡/高铁等高频常用汉字） */
static void scene_zh_long_chat(void) {
    botbod_ui_menu_record_chat(
        true,
        "明天从北京飞上海再转高铁去深圳出差，帮我查一下三地天气预报，要不要带雨伞？");
    botbod_ui_menu_record_chat(
        false,
        "北京晴转多云 18℃，上海阵雨 21℃，深圳多云微风 26℃。建议随身携带折叠雨伞并预留机场安检时间。");
    /* 注入含 4 字节 Emoji、零宽变体符与超长字节（触发 UTF-8 完整码点边界截断）的真实大模型长回复 */
    botbod_ui_menu_record_chat(
        false,
        "\xF0\x9F\x8C\xA4\xEF\xB8\x8F已同步整理深圳出差清单：高铁票、会议纪要、咖啡券、充电宝与雨伞全部备齐。"
        "此外还为你预约了明早七点半的机场快线与早餐提醒，如果航班延误或天气突变会立刻通过语音播报通知你，"
        "同时自动更新日程与团队群聊状态，确保全天行程从容顺畅不误事。");
    botbod_ui_menu_debug_open_view("chats");
}

/* 复杂超长中文智能体名 + UTF-8 64 字节极限截断与非法残缺字节清洗回归场景 */
static void scene_zh_complex_bots(void) {
    static botbod_ui_bot_entry_t entries[5];
    memset(entries, 0, sizeof(entries));

    snprintf(entries[0].id, sizeof(entries[0].id), "shenzhen-travel");
    (void)botbod_utf8_copy(entries[0].display_name, sizeof(entries[0].display_name),
                           "深圳商旅天气雨伞规划小管家");

    snprintf(entries[1].id, sizeof(entries[1].id), "long-zh-trunc");
    /* 刻意构造超过 64 字节（30 个汉字 = 90 字节）触发 botbod_utf8_copy 完整码点边界截断，绝不产生半字乱码 */
    (void)botbod_utf8_copy(
        entries[1].display_name, sizeof(entries[1].display_name),
        "北京上海深圳广州杭州成都重庆武汉南京西安架构评审与自动化运维助手");

    snprintf(entries[2].id, sizeof(entries[2].id), "emoji-dirty");
    /* 刻意混入 4 字节 Emoji、变体选择符与尾部非法残缺 UTF-8 字节 \xE6\xB7 验证自动清洗零方块 */
    (void)botbod_utf8_copy(entries[2].display_name, sizeof(entries[2].display_name),
                           "\xF0\x9F\xA4\x96\xEF\xB8\x8F咖啡早餐提醒官\xE6\xB7");

    snprintf(entries[3].id, sizeof(entries[3].id), "docs-summary");
    (void)botbod_utf8_copy(entries[3].display_name, sizeof(entries[3].display_name),
                           "文档翻译与会议纪要秘书");

    snprintf(entries[4].id, sizeof(entries[4].id), "code-review");
    (void)botbod_utf8_copy(entries[4].display_name, sizeof(entries[4].display_name),
                           "全栈代码审计架构师");

    (void)botbod_ui_update_bots(entries, 5u, "long-zh-trunc");
    (void)botbod_ui_set_active_bot("long-zh-trunc", entries[1].display_name);
    sim_goto_page(SIM_PAGE_BOTS, false);
    sim_advance(SIM_STEP_MS * 6u);
}

/* P0-8 满 16 个智能体列表压测场景 */
static void scene_bots_16(void) {
    static botbod_ui_bot_entry_t entries[16];
    memset(entries, 0, sizeof(entries));
    for (int i = 0; i < 16; ++i) {
        snprintf(entries[i].id, sizeof(entries[i].id), "agent-%02d", i + 1);
        snprintf(entries[i].display_name, sizeof(entries[i].display_name), "智能体助手 %02d", i + 1);
    }
    (void)botbod_ui_update_bots(entries, 16u, "agent-04");
    sim_goto_page(SIM_PAGE_BOTS, false);
    sim_advance(SIM_STEP_MS * 4u);
    sim_scroll_page_to(SIM_PAGE_BOTS, SIM_SCROLL_TO_END, false);
}

static void scene_bots(void) {
    sim_goto_page(SIM_PAGE_BOTS, false);
}

static void scene_bots_end(void) {
    sim_goto_page(SIM_PAGE_BOTS, false);
    sim_advance(SIM_STEP_MS * 4u);
    sim_scroll_page_to(SIM_PAGE_BOTS, SIM_SCROLL_TO_END, false);
}

/* 入队一条高危审批：两个选项固定用中文文案，英文界面下由界面源码自行换成英文 */
static void scene_approval(void) {
    static botbod_ui_approval_item_t item;
    memset(&item, 0, sizeof(item));
    snprintf(item.approval_id, sizeof(item.approval_id), "5f0c2a9e-7b41-4d3a-9c1e-2f6a8b7d4e10");
    snprintf(item.interaction_id, sizeof(item.interaction_id),
             "c1a4e7d2-3b5f-4a68-8e90-1d2c3b4a5f67");
    snprintf(item.nonce_token, sizeof(item.nonce_token), "ui-sim-nonce-0001");
    snprintf(item.bot_id, sizeof(item.bot_id), "%s", s_lang_en ? "Starling" : "小椋");
    snprintf(item.action, sizeof(item.action), "device.storage.wipe");
    snprintf(item.risk_level, sizeof(item.risk_level), "high");
    if (s_lang_en) {
        snprintf(item.title, sizeof(item.title), "Wipe device storage and reset");
        snprintf(item.summary, sizeof(item.summary),
                 "This action cannot be undone. Please confirm whether to continue.");
    } else {
        snprintf(item.title, sizeof(item.title), "重置设备并清空全部存储记录");
        snprintf(item.summary, sizeof(item.summary),
                 "将清空本机全部对话记录与设置，操作不可恢复。请确认是否允许执行。");
    }
    item.ttl_seconds = 45;
    item.deadline_ms = s_now_ms + 45000ULL;
    item.option_count = 2;
    snprintf(item.options[0], sizeof(item.options[0]), "允许执行 [BOOT]");
    snprintf(item.options[1], sizeof(item.options[1]), "拒绝执行 [PWR]");
    if (!botbod_ui_enqueue_approval(&item)) {
        sim_fatal("审批入队失败：botbod_ui_enqueue_approval 返回假");
    }
}

/* 三选项与较长摘要的高危审批：验证多选项纵向排布与标题摘要不塌陷 */
static void scene_approval_multi(void) {
    static botbod_ui_approval_item_t item;
    memset(&item, 0, sizeof(item));
    snprintf(item.approval_id, sizeof(item.approval_id), "8a3d1f0c-2e6b-4b11-9a5d-7c8e9f0a1b2c");
    snprintf(item.interaction_id, sizeof(item.interaction_id),
             "e4b2c1d0-9f8a-4e7d-8c6b-5a4d3c2b1a0f");
    snprintf(item.nonce_token, sizeof(item.nonce_token), "ui-sim-nonce-multi");
    snprintf(item.bot_id, sizeof(item.bot_id), "%s", s_lang_en ? "Starling" : "小椋");
    snprintf(item.action, sizeof(item.action), "device.network.reset");
    snprintf(item.risk_level, sizeof(item.risk_level), "medium");
    if (s_lang_en) {
        snprintf(item.title, sizeof(item.title), "Reset network & clear pairing");
        snprintf(item.summary, sizeof(item.summary),
                 "Saved Wi-Fi and Hub tokens will be cleared and the device will re-enter setup mode.");
    } else {
        snprintf(item.title, sizeof(item.title), "重置网络并清除配网凭证");
        snprintf(item.summary, sizeof(item.summary),
                 "将清除已保存的无线网络与中枢访问令牌，设备将重新进入配网状态。请选择操作模式。");
    }
    item.ttl_seconds = 60;
    item.deadline_ms = s_now_ms + 60000ULL;
    item.option_count = 3;
    snprintf(item.options[0], sizeof(item.options[0]), "允许执行");
    snprintf(item.options[1], sizeof(item.options[1]), "暂停等待");
    snprintf(item.options[2], sizeof(item.options[2]), "拒绝执行");
    if (!botbod_ui_enqueue_approval(&item)) {
        sim_fatal("多选项审批入队失败：botbod_ui_enqueue_approval 返回假");
    }
}

/* 四选项高危审批：同时覆盖审核样本高频汉字与溢出可滚按钮区排版 */
static void scene_approval_4opt(void) {
    static botbod_ui_approval_item_t item;
    memset(&item, 0, sizeof(item));
    snprintf(item.approval_id, sizeof(item.approval_id), "9c4e2a1b-7d5f-4c22-8b3e-1a2b3c4d5e6f");
    snprintf(item.interaction_id, sizeof(item.interaction_id),
             "f5c3d2e1-0a9b-4f8e-9d7c-6b5e4d3c2b1a");
    snprintf(item.nonce_token, sizeof(item.nonce_token), "ui-sim-nonce-4opt");
    snprintf(item.bot_id, sizeof(item.bot_id), "小椋");
    snprintf(item.action, sizeof(item.action), "ops.db.destructive_exec");
    snprintf(item.risk_level, sizeof(item.risk_level), "high");
    snprintf(item.title, sizeof(item.title), "删除生产数据库命令并重启服务");
    snprintf(item.summary, sizeof(item.summary),
             "涉及项目仓库变更、银行转账与购买订单核验，高危操作不可恢复。请选择处理方式。");
    item.ttl_seconds = 60;
    item.deadline_ms = s_now_ms + 60000ULL;
    item.option_count = 4;
    snprintf(item.options[0], sizeof(item.options[0]), "允许执行");
    snprintf(item.options[1], sizeof(item.options[1]), "仅先备份");
    snprintf(item.options[2], sizeof(item.options[2]), "延后处理");
    snprintf(item.options[3], sizeof(item.options[3]), "拒绝执行");
    if (!botbod_ui_enqueue_approval(&item)) {
        sim_fatal("四选项审批入队失败：botbod_ui_enqueue_approval 返回假");
    }
}

static bool sim_tree_has_label_substr(lv_obj_t *obj, const char *needle) {
    if (!obj || !needle) {
        return false;
    }
    if (lv_obj_check_type(obj, &lv_label_class) && lv_obj_is_visible(obj)) {
        const char *t = lv_label_get_text(obj);
        if (t && strstr(t, needle) != NULL) {
            return true;
        }
    }
    uint32_t cnt = lv_obj_get_child_count(obj);
    for (uint32_t i = 0; i < cnt; ++i) {
        if (sim_tree_has_label_substr(lv_obj_get_child(obj, (int32_t)i), needle)) {
            return true;
        }
    }
    return false;
}

static bool sim_find_button_label_center(lv_obj_t *obj, const char *exact_text,
                                         int32_t *out_x, int32_t *out_y) {
    if (!obj || !exact_text) {
        return false;
    }
    if (lv_obj_check_type(obj, &lv_label_class) && lv_obj_is_visible(obj)) {
        lv_obj_t *parent = lv_obj_get_parent(obj);
        const char *t = lv_label_get_text(obj);
        if (parent && lv_obj_has_flag(parent, LV_OBJ_FLAG_CLICKABLE) &&
            t && strcmp(t, exact_text) == 0) {
            lv_area_t a;
            lv_obj_get_coords(parent, &a);
            if (out_x) *out_x = (a.x1 + a.x2) / 2;
            if (out_y) *out_y = (a.y1 + a.y2) / 2;
            return true;
        }
    }
    uint32_t cnt = lv_obj_get_child_count(obj);
    for (uint32_t i = 0; i < cnt; ++i) {
        if (sim_find_button_label_center(lv_obj_get_child(obj, (int32_t)i), exact_text, out_x, out_y)) {
            return true;
        }
    }
    return false;
}

/* 端到端真实手势、物理键返回、审批防误触、录音抢占与主题热联动自动化强断言审计场景 */
static void scene_interactive_audit(void) {
    /* 1. 主页上下揉脸往返抖动不应误触快捷面板 */
    sim_touch_press(233, 250);
    sim_advance(SIM_STEP_MS * 2u);
    sim_touch_move(233, 215);
    sim_advance(SIM_STEP_MS * 2u);
    sim_touch_move(233, 255);
    sim_advance(SIM_STEP_MS * 2u);
    sim_touch_move(233, 210);
    sim_advance(SIM_STEP_MS * 2u);
    sim_touch_release();
    sim_advance(SIM_STEP_MS * 4u);
    if (!botbod_ui_menu_is_main_page()) {
        sim_fatal("主页小幅往返揉脸误触发了非主页视图");
    }

    /* 2. 主页单向上滑呼出快捷面板（含平滑滑入），再从上半屏精灵区下滑平滑收起并验证可重入 */
    sim_touch_drag(233, 340, 233, 180, 10, true);
    sim_advance(320u);
    if (botbod_ui_menu_is_main_page()) {
        sim_fatal("主页单向上滑未能打开快捷控制面板");
    }
    sim_touch_drag(233, 85, 233, 195, 10, true);
    sim_advance(320u);
    if (!botbod_ui_menu_is_main_page()) {
        sim_fatal("快捷控制面板上半屏精灵区下滑未能收起回到主页");
    }

    /* 3. 主页单向下滑呼出历史对话（含平滑滑入），再短按 PWR 平滑退回主页且绝不偷开录音 */
    sim_touch_drag(233, 120, 233, 285, 10, true);
    sim_advance(320u);
    if (botbod_ui_menu_is_main_page()) {
        sim_fatal("主页单向下滑未能打开历史对话页");
    }
    if (!botbod_ui_menu_handle_back_button()) {
        sim_fatal("历史对话页短按 PWR 返回接口返回了假");
    }
    sim_advance(320u);
    if (!botbod_ui_menu_is_main_page() || s_talking) {
        sim_fatal("历史对话页返回主页失败或异常开启了后台录音");
    }

    /* 4. 核验思考短词与浅冰白回复卡全过程人物零位移（严禁弹字推动精灵上下移动）及平滑淡入淡出、顶栏微光律动 */
    s_compose_shift_steps = 0u;
    s_compose_shift_max_jump = 0;
    s_sub_opa_saw_mid = false;
    s_mood_state = 2u;
    sim_advance(420u);
    if (s_last_compose_shift_y != 0 || s_compose_shift_steps != 0u) {
        sim_fatal("思考态弹字期间精灵发生非预期移动（shift=%d, steps=%u）",
                  (int)s_last_compose_shift_y, (unsigned)s_compose_shift_steps);
    }
    if (!s_sub_opa_saw_mid || s_last_sub_opa != 255u) {
        sim_fatal("思考态短词淡入存在硬跳或未完全显示（mid_opa=%d, opa=%u）",
                  s_sub_opa_saw_mid ? 1 : 0, (unsigned)s_last_sub_opa);
    }

    s_compose_shift_steps = 0u;
    s_compose_shift_max_jump = 0;
    s_avatar_mini_steps = 0u;
    s_sub_opa_saw_mid = false;
    s_mood_state = 3u;
    s_audio_level = 0.65f;
    botbod_app_show_subtitle(
        "硬件直出柔冷白 22px 大字回复气泡与顶部呼吸柔光晕测试，同时验证长句语义均衡分页与轻点翻页。接下来这条回复会自动均衡拆成两页，方便顺畅阅读，点击气泡即可丝滑翻页。");
    sim_advance(520u);
    if (s_last_compose_shift_y != 0 || s_compose_shift_steps != 0u) {
        sim_fatal("回复卡弹字期间精灵构图偏移非零（shift=%d, steps=%u）",
                  (int)s_last_compose_shift_y, (unsigned)s_compose_shift_steps);
    }
    if (s_last_avatar_mini_scale_q8 != 113u || s_last_avatar_mini_cy != 358 || s_avatar_mini_steps < 4u) {
        sim_fatal("回复态底部微缩小精灵未平滑缓动落位（scale=%u, cy=%d, steps=%u）",
                  (unsigned)s_last_avatar_mini_scale_q8, (int)s_last_avatar_mini_cy,
                  (unsigned)s_avatar_mini_steps);
    }
    if (!s_last_reply_chrome_vis || s_last_reply_audio_q8 == 0u || s_last_reply_chrome_opa != 255u) {
        sim_fatal("回复态未同步顶部呼吸柔光晕律动（vis=%d, audio=%u, copa=%u）",
                  s_last_reply_chrome_vis ? 1 : 0,
                  (unsigned)s_last_reply_audio_q8, (unsigned)s_last_reply_chrome_opa);
    }
    if (!s_sub_opa_saw_mid || s_last_sub_opa != 255u || s_last_sub_dy != 0) {
        sim_fatal("回复卡淡入上浮存在硬跳或未完全落位（mid_opa=%d, opa=%u, dy=%d）",
                  s_sub_opa_saw_mid ? 1 : 0, (unsigned)s_last_sub_opa, (int)s_last_sub_dy);
    }
    if (s_last_reply_page_cnt < 2u || s_last_reply_page_idx != 0u) {
        sim_fatal("长回复未正确触发语义均衡分页（idx=%u, cnt=%u）",
                  (unsigned)s_last_reply_page_idx, (unsigned)s_last_reply_page_cnt);
    }
    /* 轻点回复卡应柔切翻至第 2 页且底部微缩精灵稳居原位不抖动 */
    sim_touch_tap(233, 170);
    sim_advance(400u);
    if (s_last_reply_page_idx != 1u || s_last_sub_opa != 255u || s_last_avatar_mini_scale_q8 != 113u) {
        sim_fatal("轻点长回复气泡未能柔切翻至第 2 页（idx=%u, opa=%u, scale=%u）",
                  (unsigned)s_last_reply_page_idx, (unsigned)s_last_sub_opa,
                  (unsigned)s_last_avatar_mini_scale_q8);
    }

    /* 4B. 回复卡展示期间再次启动语音监听 -> 须双向错峰（回复卡退清前声波不得叠字撞车）且小精灵丝滑放大归位 */
    s_compose_shift_steps = 0u;
    s_compose_shift_max_jump = 0;
    s_avatar_mini_steps = 0u;
    s_sub_opa_saw_mid = false;
    s_talking = true;
    s_mood_state = 1u;
    bool arc_collided = false;
    for (int st = 0; st < 30; ++st) {
        sim_advance(SIM_STEP_MS);
        if (s_last_sub_opa > 0u && s_last_voice_arc_opa > 0u) {
            arc_collided = true;
        }
    }
    if (arc_collided) {
        sim_fatal("回复卡退场期间声波双胶囊提前抢显产生叠字穿帮");
    }
    if (s_last_compose_shift_y != 0 || s_compose_shift_steps != 0u || s_last_sub_opa != 0u ||
        s_last_reply_chrome_vis || s_last_avatar_mini_scale_q8 != 256u || s_last_avatar_mini_cy != 233) {
        sim_fatal("语音启听未平滑收起回复卡或小精灵未放大归位（shift=%d, opa=%u, chrome=%d, scale=%u, cy=%d）",
                  (int)s_last_compose_shift_y, (unsigned)s_last_sub_opa,
                  s_last_reply_chrome_vis ? 1 : 0,
                  (unsigned)s_last_avatar_mini_scale_q8, (int)s_last_avatar_mini_cy);
    }
    if (!s_sub_opa_saw_mid) {
        sim_fatal("回复卡收起淡出过程存在单帧硬跳（mid_opa=%d）", s_sub_opa_saw_mid ? 1 : 0);
    }
    if (s_last_voice_arc_opa < 200u) {
        sim_fatal("回复卡清退后右上角语音声波未能正常淡入（arc_opa=%u）", (unsigned)s_last_voice_arc_opa);
    }

    /* 4C. 刚结束语音监听遇到空录秒回待机（mood: 1 -> 2 仅 90ms -> 0）-> 130ms 防抖保护，精灵全程稳守 0 零抽搐 */
    s_talking = false;
    s_mood_state = 2u;
    sim_advance(90u);
    if (s_last_compose_shift_y != 0 || s_compose_shift_steps != 0u) {
        sim_fatal("空录秒停 90ms 内精灵发生非预期移动（shift=%d, steps=%u）",
                  (int)s_last_compose_shift_y, (unsigned)s_compose_shift_steps);
    }
    s_mood_state = 0u;
    sim_advance(260u);
    if (s_last_compose_shift_y != 0 || s_last_sub_opa != 0u) {
        sim_fatal("空录秒回待机后构图偏移或字幕未保持归零（shift=%d, opa=%u）",
                  (int)s_last_compose_shift_y, (unsigned)s_last_sub_opa);
    }

    /* 4D. 正常停录持续思考（mood: 1 -> 2 保持 600ms）-> 声波淡出后平滑显现思考短词且精灵稳居原位零位移 */
    s_talking = true;
    s_mood_state = 1u;
    sim_advance(240u);
    s_talking = false;
    s_mood_state = 2u;
    sim_advance(620u);
    if (s_last_compose_shift_y != 0 || s_compose_shift_steps != 0u || s_last_sub_opa != 255u) {
        sim_fatal("正常语音停录后思考态精灵移动或思考短词未显现（shift=%d, steps=%u, opa=%u）",
                  (int)s_last_compose_shift_y, (unsigned)s_compose_shift_steps, (unsigned)s_last_sub_opa);
    }
    s_mood_state = 0u;
    sim_advance(420u);
    if (s_last_compose_shift_y != 0 || s_compose_shift_steps != 0u || s_last_sub_opa != 0u) {
        sim_fatal("思考态退回待机后精灵移动或短词未淡出（shift=%d, steps=%u, opa=%u）",
                  (int)s_last_compose_shift_y, (unsigned)s_compose_shift_steps, (unsigned)s_last_sub_opa);
    }

    /* 4E. 快捷控制面板直切录音笔记卡：过渡期间旧面板保底不闪主页，落定后干净切入笔记卡 */
    sim_touch_drag(233, 340, 233, 180, 10, true);
    sim_advance(320u);
    int32_t nx = 0, ny = 0;
    if (sim_find_button_label_center(lv_layer_top(), "笔记", &nx, &ny)) {
        sim_touch_tap(nx, ny);
        sim_advance(48u);
        if (!sim_tree_has_label_substr(lv_layer_top(), "设置")) {
            sim_fatal("快捷面板直切录音笔记卡过渡初期提前隐藏旧面板导致闪现主页");
        }
        sim_advance(320u);
        if (!sim_tree_has_label_substr(lv_layer_top(), "翻转控录")) {
            sim_fatal("快捷面板直切录音笔记卡过渡完成后未呈现笔记卡");
        }
        (void)botbod_ui_menu_handle_back_button();
        sim_advance(320u);
    } else {
        (void)botbod_ui_menu_handle_back_button();
        sim_advance(320u);
    }

    /* 5. 录音笔记卡翻转控录 -> 录制 1.5s -> 高危审批抢占（须停录、归位精灵、防拖动误触、轻点提交并平滑退场） */
    s_mood_state = 0u;
    s_audio_level = 0.45f;
    botbod_ui_menu_debug_open_view("notes");
    sim_advance(SIM_STEP_MS * 4u);
    botbod_ui_menu_on_imu_flip();
    sim_advance(1500u);
    if (!s_talking) {
        sim_fatal("录音笔记卡翻转手势未能启动录音");
    }
    scene_approval();
    sim_advance(320u);
    if (s_talking || s_last_compose_shift_y != 0) {
        sim_fatal("高危审批抢占录音笔记卡后未停止采音或未归位精灵偏移");
    }
    int32_t ax = 0, ay = 0;
    if (!sim_find_button_label_center(lv_layer_top(), "允许执行", &ax, &ay)) {
        sim_fatal("未在高危审批浮层找到“允许执行”按钮");
    }
    /* 在按钮上按下并拖动 26px 松手，必须被防拖动误触拦截 */
    sim_touch_drag(ax, ay, ax + 26, ay, 6, true);
    sim_advance(SIM_STEP_MS * 4u);
    if (!botbod_ui_has_approval()) {
        sim_fatal("高危审批按钮未拦截手指滑动拖动误触");
    }
    /* 正常轻点允许执行并等待 180ms 弹窗平滑退场完全闭环，核验主页原子态恢复 */
    sim_touch_tap(ax, ay);
    sim_advance(320u);
    if (botbod_ui_has_approval() || !botbod_ui_menu_is_main_page()) {
        sim_fatal("高危审批轻点“允许执行”后未完成裁决和平滑退场归位主页");
    }

    /* 6. 一级设置主目录 -> 点击进入“个性化”二级纯黑子页（含 220ms 滑入动画）-> 点色球 -> 短按 PWR 滑回主目录 */
    botbod_ui_menu_debug_open_view("settings_root");
    sim_advance(SIM_STEP_MS * 4u);
    int32_t sx = 0, sy = 0;
    if (!sim_find_button_label_center(lv_screen_active(), "个性化", &sx, &sy)) {
        sim_fatal("设置一级主目录未找到“个性化”入口药丸");
    }
    sim_touch_tap(sx, sy);
    sim_advance(360u);
    if (!sim_tree_has_label_substr(lv_screen_active(), "当前配色：琥珀金")) {
        sim_fatal("点击进入个性化二级子页动画完成后未显示“当前配色：琥珀金”");
    }
    /* 主题色球行位于屏幕中部偏上（slot 3 紫罗兰大约在 x=278, y=195），点击切换 */
    sim_touch_tap(278, 195);
    sim_advance(SIM_STEP_MS * 8u);
    if (sim_tree_has_label_substr(lv_screen_active(), "当前配色：琥珀金")) {
        sim_fatal("真实点击主题色球后“当前配色”副标题仍死锁在旧主题“琥珀金”");
    }
    /* 短按返回键平滑退回设置一级主目录，再验证一级主目录完整可见 */
    if (!botbod_ui_menu_handle_back_button()) {
        sim_fatal("个性化二级子页短按 PWR 返回失败");
    }
    sim_advance(360u);
    if (!sim_find_button_label_center(lv_screen_active(), "显示与声音", &sx, &sy)) {
        sim_fatal("二级子页平滑退回一级设置主目录后未正确恢复目录列表");
    }

    /* 7. 电源滑动确认条：半途 45% 拖放必须回弹不重启，拖至 92% 必须触发重启并平滑收起 */
    s_restart_req_count = 0u;
    botbod_ui_menu_debug_open_view("slide_reboot");
    sim_advance(SIM_STEP_MS * 6u);
    /* 滑块轨宽 288 居中（x=89..377），初始圆形滑块中心约在 x=120, y=274 */
    sim_touch_drag(120, 274, 215, 274, 8, true);
    sim_advance(300u);
    if (s_restart_req_count != 0u) {
        sim_fatal("滑动确认条仅拖动至半途即误触发了设备重启");
    }
    sim_touch_drag(120, 274, 360, 274, 12, true);
    sim_advance(320u);
    if (s_restart_req_count != 1u) {
        sim_fatal("滑动确认条拖动到底(>=82%%)未能触发设备重启");
    }

    /* 恢复首页截帧留档 */
    botbod_ui_menu_debug_set_theme(0);
    botbod_ui_menu_debug_open_view("home");
    sim_advance(SIM_STEP_MS * 6u);
}

/*
 * 横滑中间帧：在主页右侧按下，匀速向左拖动半个屏幕宽度后停住不松手，
 * 页面就停在“主页滑出一半、设置页滑入一半”的位置。走的是真实的触摸与滚动路径。
 */
static void scene_swipe_mid(void) {
    int32_t y = SIM_SCREEN_H / 2;
    int32_t x_start = SIM_SCREEN_W * 3 / 4;
    int32_t x_end = x_start - SIM_SCREEN_W / 2;
    sim_touch_drag(x_start, y, x_end, y, 14, false);
}

typedef struct {
    const char *name;
    const char *desc;
    bool lang_en;
    bool trial_80mhz;
    void (*action)(void);
    uint32_t settle_ms;
} sim_scene_t;

/*
 * 场景表：每个进程只渲染其中一个场景。
 * 字段依次为：名称、中文说明、是否英文界面、是否以 80 MHz 试运行模式冷启、场景动作、落定时间（毫秒）。
 */
static const sim_scene_t k_scenes[] = {
    {"home", "主页", false, false, scene_none, SIM_SETTLE_MS},
    {"home_en", "主页（英文）", true, false, scene_none, SIM_SETTLE_MS},
    /* Toast 只显示两秒多，落定时间取短一些，保证截帧时它还在屏幕上 */
    {"home_toast", "主页弹出 Toast", false, false, scene_home_toast, 600u},
    {"home_ptt_listen", "主页按住说话弧形声波", false, false, scene_home_ptt_listen, 600u},
    {"home_voice_muted", "主页静默点阵与静音斜杠麦声波", false, false, scene_home_voice_muted, 600u},
    {"home_thinking", "主页思考态无框纯白短词", false, false, scene_home_thinking, 600u},
    {"home_thinking_en", "主页思考态无框纯白短词（英文）", true, false, scene_home_thinking, 600u},
    {"home_voice_sub", "主页22px柔冷白回复气泡与底部微缩小精灵（琥珀金）", false, false, scene_home_voice_sub, 600u},
    {"home_voice_sub_en", "主页22px柔冷白回复气泡与底部微缩小精灵（英文）", true, false, scene_home_voice_sub, 600u},
    {"home_voice_sub_sky", "主页22px柔冷白回复气泡与底部微缩小精灵（晴空蓝）", false, false, scene_home_voice_sub_sky, 600u},
    {"home_voice_long", "主页长回复语义分页第1页与多页圆点", false, false, scene_home_voice_long, 600u},
    {"home_voice_long_en", "主页长回复语义分页第1页与多页圆点（英文）", true, false, scene_home_voice_long, 600u},
    {"home_voice_long_p2", "主页长回复轻点翻页第2页与多页圆点", false, false, scene_home_voice_long_p2, 420u},
    {"shortcuts", "主页上滑快捷控制面板（琥珀金）", false, false, scene_shortcuts, 400u},
    {"shortcuts_en", "主页上滑快捷控制面板（英文）", true, false, scene_shortcuts, 400u},
    {"shortcuts_sky", "主页上滑快捷控制面板（晴空蓝）", false, false, scene_shortcuts_sky, 400u},
    {"past_chats", "主页下滑历史对话气泡页", false, false, scene_past_chats, 400u},
    {"past_chats_en", "主页下滑历史对话气泡页（英文）", true, false, scene_past_chats, 400u},
    {"zh_long_chat", "高频中文长对话与 UTF-8 截断清洗回归", false, false, scene_zh_long_chat, 400u},
    {"zh_complex_bots", "复杂超长中文智能体名与截断清洗回归", false, false, scene_zh_complex_bots, 400u},
    {"voice_notes", "全主题色录音笔记卡", false, false, scene_voice_notes, 400u},
    {"voice_notes_en", "全主题色录音笔记卡（英文）", true, false, scene_voice_notes, 400u},
    {"slide_reboot", "电源重启滑动确认条", false, false, scene_slide_reboot, 400u},
    {"slide_reboot_en", "电源重启滑动确认条（英文）", true, false, scene_slide_reboot, 400u},
    {"slide_reset", "重置设备滑动确认条", false, false, scene_slide_reset, 400u},
    {"slide_reset_en", "重置设备滑动确认条（英文）", true, false, scene_slide_reset, 400u},
    {"settings", "设置一级主目录", false, false, scene_settings, SIM_SETTLE_MS},
    {"settings_en", "设置一级主目录（英文）", true, false, scene_settings, SIM_SETTLE_MS},
    {"settings_conn", "二级纯黑子页：连接", false, false, scene_settings_conn, 500u},
    {"settings_conn_en", "二级纯黑子页：连接（英文）", true, false, scene_settings_conn, 500u},
    {"settings_display", "二级纯黑子页：显示与声音", false, false, scene_settings_display, 500u},
    {"settings_display_en", "二级纯黑子页：显示与声音（英文）", true, false, scene_settings_display, 500u},
    {"settings_low_slider", "二级显示页 0%~10% 低值滑块", false, false, scene_settings_low_slider, 500u},
    {"settings_mid", "二级显示页五档熄屏大球", false, false, scene_settings_mid, SIM_SETTLE_MS},
    {"settings_end", "二级个性化页（琥珀金曲面色轮）", false, false, scene_settings_end, SIM_SETTLE_MS},
    {"settings_personal", "二级个性化页（紫罗兰全联动）", false, false, scene_settings_personal, 500u},
    {"settings_personal_en", "二级个性化页（英文紫罗兰全联动）", true, false, scene_settings_personal, 500u},
    {"settings_device", "二级纯黑子页：设备与实心重置标", false, false, scene_settings_device, 500u},
    {"settings_device_en", "二级纯黑子页：设备与实心重置标（英文）", true, false, scene_settings_device, 500u},
    {"settings_wardrobe", "三级纯黑子页：全身衣橱、AI定制进度与自动穿搭", false, false, scene_settings_wardrobe, 500u},
    {"settings_wardrobe_en", "三级纯黑子页：全身衣橱、AI定制进度与自动穿搭（英文）", true, false, scene_settings_wardrobe, 500u},
    {"wardrobe_transform_weave", "魔法星光变身：双螺旋流光编织与进度弧(64%)", false, false, scene_wardrobe_transform_weave, 420u},
    {"wardrobe_transform_burst", "魔法星光变身：星芒绽放与法式默剧装亮相", false, false, scene_wardrobe_transform_burst, 240u},
    {"wardrobe_raincoat_rain", "全身实穿：亮黄连帽小雨衣 + 细雨粒子", false, false, scene_wardrobe_raincoat_rain, 420u},
    {"wardrobe_pajamas_stars", "全身实穿：雾蓝星空连体睡衣 + 星光粒子", false, false, scene_wardrobe_pajamas_stars, 420u},
    {"bots", "智能体与设备页顶部", false, false, scene_bots, SIM_SETTLE_MS},
    {"bots_en", "智能体与设备页顶部（英文）", true, false, scene_bots, SIM_SETTLE_MS},
    {"bots_end", "智能体与设备页滚动到底部", false, false, scene_bots_end, SIM_SETTLE_MS},
    {"bots_16", "满 16 个智能体滚动到底部", false, false, scene_bots_16, 600u},
    {"bots_softap", "智能体与设备页 SoftAP 配网卡片", false, false, scene_bots_softap, 400u},
    {"bots_softap_en", "智能体与设备页 SoftAP 配网卡片（英文）", true, false, scene_bots_softap, 400u},
    {"approval", "高危审批浮层", false, false, scene_approval, SIM_SETTLE_MS},
    {"approval_en", "高危审批浮层（英文）", true, false, scene_approval, SIM_SETTLE_MS},
    {"approval_multi", "多选项审批浮层", false, false, scene_approval_multi, SIM_SETTLE_MS},
    {"approval_multi_en", "多选项审批浮层（英文）", true, false, scene_approval_multi, SIM_SETTLE_MS},
    {"approval_4opt", "四选项高危审批浮层", false, false, scene_approval_4opt, SIM_SETTLE_MS},
    {"trial_80mhz", "80 MHz 试运行确认弹窗", false, true, scene_none, SIM_SETTLE_MS},
    {"trial_80mhz_en", "80 MHz 试运行确认弹窗（英文）", true, true, scene_none, SIM_SETTLE_MS},
    /* 中间帧场景：手指按住不动，只多等几帧让画面刷新，不做长时间落定 */
    {"swipe_mid", "主页向设置页横滑的中间帧", false, false, scene_swipe_mid, 160u},
    {"interactive_audit", "全链路手势/按键/审批/主题/滑块交互回归", false, false, scene_interactive_audit, 200u},
};

#define SIM_SCENE_COUNT (sizeof(k_scenes) / sizeof(k_scenes[0]))

static const sim_scene_t *sim_find_scene(const char *name) {
    for (size_t i = 0; i < SIM_SCENE_COUNT; ++i) {
        if (strcmp(k_scenes[i].name, name) == 0) {
            return &k_scenes[i];
        }
    }
    return NULL;
}

/* ====================================================================== */
/* 六、缺字检查、帧输出与入口函数                                            */
/* ====================================================================== */

/* 解码一个 UTF-8 码点并前移下标；遇到非法序列返回替换字符并只前移一个字节 */
static uint32_t sim_utf8_next(const char *txt, size_t *index) {
    const unsigned char *s = (const unsigned char *)txt + *index;
    uint32_t cp;
    size_t need;
    if (s[0] < 0x80u) {
        cp = s[0];
        need = 0;
    } else if ((s[0] & 0xE0u) == 0xC0u) {
        cp = s[0] & 0x1Fu;
        need = 1;
    } else if ((s[0] & 0xF0u) == 0xE0u) {
        cp = s[0] & 0x0Fu;
        need = 2;
    } else if ((s[0] & 0xF8u) == 0xF0u) {
        cp = s[0] & 0x07u;
        need = 3;
    } else {
        *index += 1;
        return 0xFFFDu;
    }
    for (size_t i = 1; i <= need; ++i) {
        if ((s[i] & 0xC0u) != 0x80u) {
            *index += 1;
            return 0xFFFDu;
        }
        cp = (cp << 6) | (s[i] & 0x3Fu);
    }
    *index += need + 1u;
    return cp;
}

#define SIM_MISSING_CAP 64u
static uint32_t s_missing_cps[SIM_MISSING_CAP];
static size_t s_missing_count = 0;
static char s_missing_sample[160] = "";

static void sim_record_missing_glyph(uint32_t cp, const char *text) {
    for (size_t i = 0; i < s_missing_count; ++i) {
        if (s_missing_cps[i] == cp) {
            return;
        }
    }
    if (s_missing_count < SIM_MISSING_CAP) {
        s_missing_cps[s_missing_count++] = cp;
    }
    if (s_missing_sample[0] == '\0' && text) {
        /* 取文本的第一行作为示例，并保证不会在多字节字符中间截断 */
        size_t i = 0;
        size_t out = 0;
        while (text[i] != '\0' && text[i] != '\n') {
            size_t next = i;
            (void)sim_utf8_next(text, &next);
            if (out + (next - i) >= sizeof(s_missing_sample)) {
                break;
            }
            memcpy(&s_missing_sample[out], &text[i], next - i);
            out += next - i;
            i = next;
        }
        s_missing_sample[out] = '\0';
    }
}

/*
 * 缺字检查：遍历当前画面上所有可见的文本标签，逐字确认所用字库里有对应字形。
 * 缺字在预览图和真机上都会显示成占位方框。只检查标签控件；其它自绘文字的控件
 * 由 LVGL 自身的缺字警告日志兜底。
 */
static void sim_check_glyphs(lv_obj_t *obj) {
    if (!obj) {
        return;
    }
    if (lv_obj_check_type(obj, &lv_label_class) && lv_obj_is_visible(obj)) {
        const char *text = lv_label_get_text(obj);
        const lv_font_t *font = lv_obj_get_style_text_font(obj, LV_PART_MAIN);
        size_t i = 0;
        while (text && font && text[i] != '\0') {
            uint32_t cp = sim_utf8_next(text, &i);
            if (cp < 0x20u) {
                continue;
            }
            lv_font_glyph_dsc_t glyph;
            bool found = lv_font_get_glyph_dsc(font, &glyph, cp, 0);
            if (!found || glyph.is_placeholder) {
                sim_record_missing_glyph(cp, text);
            }
        }
    }
    uint32_t child_count = lv_obj_get_child_count(obj);
    for (uint32_t i = 0; i < child_count; ++i) {
        sim_check_glyphs(lv_obj_get_child(obj, (int32_t)i));
    }
}

static void sim_report_missing_glyphs(void) {
    if (s_missing_count == 0) {
        return;
    }
    fprintf(stderr, "[界面预览器] 缺字警告（场景 %s）：当前画面有 %zu 个字符在所用字库里没有字形，"
                    "预览图与真机上都会显示成占位方框：",
            s_active_scene_name, s_missing_count);
    for (size_t i = 0; i < s_missing_count; ++i) {
        uint32_t cp = s_missing_cps[i];
        char utf8[5] = {0};
        if (cp < 0x80u) {
            utf8[0] = (char)cp;
        } else if (cp < 0x800u) {
            utf8[0] = (char)(0xC0u | (cp >> 6));
            utf8[1] = (char)(0x80u | (cp & 0x3Fu));
        } else if (cp < 0x10000u) {
            utf8[0] = (char)(0xE0u | (cp >> 12));
            utf8[1] = (char)(0x80u | ((cp >> 6) & 0x3Fu));
            utf8[2] = (char)(0x80u | (cp & 0x3Fu));
        } else {
            utf8[0] = (char)(0xF0u | (cp >> 18));
            utf8[1] = (char)(0x80u | ((cp >> 12) & 0x3Fu));
            utf8[2] = (char)(0x80u | ((cp >> 6) & 0x3Fu));
            utf8[3] = (char)(0x80u | (cp & 0x3Fu));
        }
        fprintf(stderr, "%s%s(U+%04X)", i == 0 ? "" : "、", utf8, (unsigned)cp);
    }
    fprintf(stderr, "；首次出现在文本“%s”里。请重新生成字库或更换文案\n", s_missing_sample);
}

/* 读入形象画布：原始 RGB565，小端，每像素两字节，共 466x466 像素；同时留存原图副本供微缩托底仿真 */
static void sim_load_canvas(const char *path) {
    s_canvas_buf = heap_caps_aligned_calloc(16u, 1u, SIM_FRAME_BYTES, MALLOC_CAP_SPIRAM);
    s_canvas_src_buf = heap_caps_aligned_calloc(16u, 1u, SIM_FRAME_BYTES, MALLOC_CAP_SPIRAM);
    if (!s_canvas_buf || !s_canvas_src_buf) {
        sim_fatal("分配 %zu 字节形象画布失败", SIM_FRAME_BYTES);
    }
    if (!path) {
        /* 没有指定画布文件时用一幅内置的径向渐变图代替，保证可执行文件可以单独运行 */
        fprintf(stderr, "[界面预览器] 提示：没有用 --canvas 指定形象画布文件，改用内置渐变测试图\n");
        const int32_t cx = SIM_SCREEN_W / 2;
        const int32_t cy = SIM_SCREEN_H / 2;
        const int32_t r2 = cx * cx;
        for (int32_t y = 0; y < SIM_SCREEN_H; ++y) {
            for (int32_t x = 0; x < SIM_SCREEN_W; ++x) {
                int32_t d2 = (x - cx) * (x - cx) + (y - cy) * (y - cy);
                int32_t t = d2 >= r2 ? 0 : 255 - (d2 * 255) / r2;
                uint16_t r5 = (uint16_t)((20 + t * 60 / 255) >> 3);
                uint16_t g6 = (uint16_t)((30 + t * 90 / 255) >> 2);
                uint16_t b5 = (uint16_t)((60 + t * 150 / 255) >> 3);
                s_canvas_buf[(size_t)y * SIM_SCREEN_W + (size_t)x] =
                    (uint16_t)((r5 << 11) | (g6 << 5) | b5);
            }
        }
        memcpy(s_canvas_src_buf, s_canvas_buf, SIM_FRAME_BYTES);
        return;
    }
    FILE *fp = fopen(path, "rb");
    if (!fp) {
        sim_fatal("打不开形象画布文件：%s", path);
    }
    uint8_t *raw = malloc(SIM_FRAME_BYTES + 1u);
    if (!raw) {
        fclose(fp);
        sim_fatal("分配画布读取缓冲失败");
    }
    size_t got = fread(raw, 1, SIM_FRAME_BYTES + 1u, fp);
    fclose(fp);
    if (got != SIM_FRAME_BYTES) {
        free(raw);
        if (got > SIM_FRAME_BYTES) {
            sim_fatal("形象画布文件太大：%s 应该正好是 %zu 字节（466x466 像素、每像素两字节）", path,
                      SIM_FRAME_BYTES);
        }
        sim_fatal("形象画布文件太小：%s 应该正好是 %zu 字节（466x466 像素、每像素两字节），"
                  "实际只有 %zu 字节",
                  path, SIM_FRAME_BYTES, got);
    }
    for (size_t i = 0; i < SIM_FRAME_PIXELS; ++i) {
        s_canvas_buf[i] = (uint16_t)((uint16_t)raw[i * 2u] | ((uint16_t)raw[i * 2u + 1u] << 8));
    }
    memcpy(s_canvas_src_buf, s_canvas_buf, SIM_FRAME_BYTES);
    free(raw);
}

/* 与真机 botbod_disp.c 像素级同源的 2x2 盒滤底部微缩小精灵合成，供仿真器 1:1 预览 */
static inline uint16_t sim_avg2_rgb565(uint16_t a, uint16_t b) {
    return (uint16_t)((a & b) + (((a ^ b) & 0xF7DEu) >> 1));
}

static void sim_apply_mini_avatar_canvas(void) {
    if (!s_canvas_buf || !s_canvas_src_buf) return;
    if (s_last_avatar_mini_scale_q8 >= 256u) {
        memcpy(s_canvas_buf, s_canvas_src_buf, SIM_FRAME_BYTES);
        return;
    }
    const int32_t w = SIM_SCREEN_W;
    const int32_t h = SIM_SCREEN_H;
    const int32_t dst_cx = w / 2;
    const int32_t src_cx = w / 2;
    const int32_t src_cy = h / 2;
    const uint16_t scale_q8 = s_last_avatar_mini_scale_q8;
    const int32_t dst_cy = s_last_avatar_mini_cy;
    const uint32_t inv_q16 = (256u << 16) / (uint32_t)scale_q8;
    const int32_t half_w = ((w / 2) * (int32_t)scale_q8) >> 8;
    const int32_t half_h = ((h / 2) * (int32_t)scale_q8) >> 8;
    int32_t dst_x0 = dst_cx - half_w;
    int32_t dst_x1 = dst_cx + half_w - 1;
    if (dst_x0 < 0) dst_x0 = 0;
    if (dst_x1 >= w) dst_x1 = w - 1;
    const int32_t dst_y0 = dst_cy - half_h;
    const int32_t dst_y1 = dst_cy + half_h - 1;

    memset(s_canvas_buf, 0, SIM_FRAME_BYTES);
    for (int32_t sy = dst_y0; sy <= dst_y1; ++sy) {
        if (sy < 0 || sy >= h) continue;
        int32_t src_y0 = src_cy + (int32_t)(((int64_t)(sy - dst_cy) * (int64_t)inv_q16) >> 16);
        if (src_y0 < 0 || src_y0 >= h) continue;
        int32_t src_y1 = (src_y0 + 1 < h) ? (src_y0 + 1) : src_y0;
        const uint16_t *ra = s_canvas_src_buf + (size_t)src_y0 * (size_t)w;
        const uint16_t *rb = s_canvas_src_buf + (size_t)src_y1 * (size_t)w;
        uint16_t *drow = s_canvas_buf + (size_t)sy * (size_t)w;
        int64_t sx_q16 = ((int64_t)src_cx << 16) + (int64_t)(dst_x0 - dst_cx) * (int64_t)inv_q16;
        for (int32_t x = dst_x0; x <= dst_x1; ++x) {
            int32_t sx = (int32_t)(sx_q16 >> 16);
            sx_q16 += (int64_t)inv_q16;
            if (sx < 0 || sx >= w) continue;
            int32_t sx1 = (sx + 1 < w) ? (sx + 1) : sx;
            uint16_t p00 = ra[sx];
            uint16_t p01 = ra[sx1];
            uint16_t p10 = rb[sx];
            uint16_t p11 = rb[sx1];
            if ((p00 | p01 | p10 | p11) != 0u) {
                drow[x] = sim_avg2_rgb565(sim_avg2_rgb565(p00, p01), sim_avg2_rgb565(p10, p11));
            }
        }
    }
}

/* 与真机 botbod_disp.c 像素级同源的顶部弧形呼吸柔光晕与分页指示点渲染 */
static void sim_draw_reply_chrome(uint16_t *fb) {
    static const uint8_t k_glow_vy[56] = {
          0,   2,   5,   8,  11,  15,  19,  23,  27,  32,  37,  42,  47,  52,  58,  64,
         70,  76,  83,  90,  97, 105, 113, 122, 132, 143, 155, 168, 182, 196, 210, 224,
        236, 246, 253, 255, 248, 232, 208, 178, 146, 114,  86,  62,  42,  27,  16,   8,
          3,   1,   0,   0,   0,   0,   0,   0,
    };
    static const uint8_t k_glow_max_rx[56] = {
         42,  47,  51,  56,  59,  63,  66,  69,  72,  75,  78,  81,  83,  86,  88,  91,
         93,  95,  97,  99, 101, 103, 105, 107, 109, 111, 113, 114, 116, 118, 119, 121,
        122, 124, 126, 127, 128, 130, 131, 133, 134, 135, 137, 138, 139, 141, 142, 143,
        144, 146, 147, 148, 149, 150, 151, 152,
    };
    uint8_t opa = s_last_reply_chrome_opa;
    if (!fb || !s_last_reply_chrome_vis || opa == 0u) return;

    const int32_t w = SIM_SCREEN_W;
    const int32_t cx = w / 2;
    const uint32_t base_r = (s_last_theme_accent_hex >> 16) & 0xFFu;
    const uint32_t base_g = (s_last_theme_accent_hex >> 8) & 0xFFu;
    const uint32_t base_b = s_last_theme_accent_hex & 0xFFu;
    const uint32_t audio_q8 = (uint32_t)s_last_reply_audio_q8;
    const int32_t target_rx = 112 + (int32_t)((42u * audio_q8) >> 8);
    const uint32_t breath_q8 = 214u + ((32u * audio_q8) >> 8);
    const uint32_t master_q8 = (breath_q8 * (uint32_t)opa) >> 8;

    for (int32_t y = 10; y <= 65; ++y) {
        uint32_t vy = (uint32_t)k_glow_vy[y - 10];
        uint32_t row_gain = (vy * master_q8) >> 8;
        if (row_gain < 3u) continue;
        int32_t row_rx = (int32_t)k_glow_max_rx[y - 10];
        if (target_rx < row_rx) row_rx = target_rx;
        if (row_rx < 12) continue;
        int32_t x0 = cx - row_rx;
        int32_t x1 = cx + row_rx;
        if (x0 < 0) x0 = 0;
        if (x1 >= w) x1 = w - 1;
        uint16_t *row = fb + (size_t)y * (size_t)w;
        const uint32_t inv_rx_q16 = (256u << 16) / (uint32_t)row_rx;
        for (int32_t x = x0; x <= x1; ++x) {
            int32_t dx = x - cx;
            if (dx < 0) dx = -dx;
            uint32_t step = ((uint32_t)dx * inv_rx_q16) >> 16;
            if (step >= 256u) continue;
            uint32_t u = 256u - step;
            uint32_t hx = (u * u * (768u - (u << 1))) >> 16;
            if (hx > 256u) hx = 256u;
            uint32_t w_q8 = (row_gain * hx) >> 8;
            if (w_q8 < 3u) continue;
            uint32_t hi = (w_q8 > 148u) ? ((w_q8 - 148u) * 118u) >> 8 : 0u;
            uint32_t r8 = ((base_r * w_q8) >> 8) + hi;
            uint32_t g8 = ((base_g * w_q8) >> 8) + hi;
            uint32_t b8 = ((base_b * w_q8) >> 8) + hi;
            if (r8 > 255u) r8 = 255u;
            if (g8 > 255u) g8 = 255u;
            if (b8 > 255u) b8 = 255u;
            uint16_t dst = row[x];
            uint32_t dr = ((uint32_t)(dst >> 11) & 31u) + (r8 >> 3);
            uint32_t dg = ((uint32_t)(dst >> 5) & 63u) + (g8 >> 2);
            uint32_t db = ((uint32_t)dst & 31u) + (b8 >> 3);
            if (dr > 31u) dr = 31u;
            if (dg > 63u) dg = 63u;
            if (db > 31u) db = 31u;
            row[x] = (uint16_t)((dr << 11) | (dg << 5) | db);
        }
    }

    uint8_t page_cnt = s_last_reply_page_cnt;
    if (page_cnt > 1u) {
        if (page_cnt > 4u) page_cnt = 4u;
        uint8_t cur_pg = s_last_reply_page_idx;
        if (cur_pg >= page_cnt) cur_pg = (uint8_t)(page_cnt - 1u);
        const uint16_t col_act = (uint16_t)(((0xF6u >> 3) << 11) | ((0xF9u >> 2) << 5) | (0xFFu >> 3));
        const uint16_t col_dim = (uint16_t)(((0x7Du >> 3) << 11) | ((0x8Au >> 2) << 5) | (0x9Eu >> 3));
        const int32_t gap = 7;
        int32_t total_w = 0;
        for (uint8_t i = 0u; i < page_cnt; ++i) {
            total_w += (i == cur_pg) ? 15 : 7;
            if (i + 1u < page_cnt) total_w += gap;
        }
        int32_t px = (w - total_w) / 2;
        for (uint8_t i = 0u; i < page_cnt; ++i) {
            bool is_cur = (i == cur_pg);
            int32_t dw = is_cur ? 15 : 7;
            uint16_t col = is_cur ? col_act : col_dim;
            uint32_t dot_opa = is_cur ? (uint32_t)opa : (((uint32_t)opa * 196u) >> 8);
            for (int32_t y = 22; y <= 28; ++y) {
                int32_t ly = y - 22;
                int32_t trim = (ly == 0 || ly == 6) ? 2 : ((ly == 1 || ly == 5) ? 1 : 0);
                uint16_t *row = fb + (size_t)y * (size_t)w;
                for (int32_t x = px + trim; x <= px + dw - 1 - trim; ++x) {
                    if (x < 0 || x >= w) continue;
                    if (dot_opa >= 250u) {
                        row[x] = col;
                    } else {
                        uint16_t bg = row[x];
                        uint32_t inv = 256u - dot_opa;
                        uint32_t r = (((bg >> 11) & 31u) * inv + ((col >> 11) & 31u) * dot_opa) >> 8;
                        uint32_t g = (((bg >> 5) & 63u) * inv + ((col >> 5) & 63u) * dot_opa) >> 8;
                        uint32_t b = ((bg & 31u) * inv + (col & 31u) * dot_opa) >> 8;
                        row[x] = (uint16_t)((r << 11) | (g << 5) | b);
                    }
                }
            }
            px += dw + gap;
        }
    }
}

static bool sim_has_suffix_ci(const char *text, const char *suffix) {
    size_t text_len = strlen(text);
    size_t suffix_len = strlen(suffix);
    if (text_len < suffix_len) {
        return false;
    }
    const char *tail = text + (text_len - suffix_len);
    for (size_t i = 0; i < suffix_len; ++i) {
        if (tolower((unsigned char)tail[i]) != tolower((unsigned char)suffix[i])) {
            return false;
        }
    }
    return true;
}

/*
 * 把帧缓冲写到文件。路径以 .ppm 结尾时写成 P6 格式的 24 位 PPM；
 * 其它情况写原始 RGB565：小端、每像素两字节、从左到右从上到下、没有文件头。
 * RGB565 的位布局是高 5 位红、中间 6 位绿、低 5 位蓝。
 */
static const char *sim_write_frame(const char *path) {
    FILE *fp = fopen(path, "wb");
    if (!fp) {
        sim_fatal("无法创建输出文件：%s", path);
    }
    bool as_ppm = sim_has_suffix_ci(path, ".ppm");
    size_t out_bytes = SIM_FRAME_PIXELS * (as_ppm ? 3u : 2u);
    uint8_t *out = malloc(out_bytes);
    if (!out) {
        fclose(fp);
        sim_fatal("分配输出缓冲失败");
    }
    for (size_t i = 0; i < SIM_FRAME_PIXELS; ++i) {
        uint16_t px = s_framebuf[i];
        if (as_ppm) {
            uint8_t r5 = (uint8_t)((px >> 11) & 0x1Fu);
            uint8_t g6 = (uint8_t)((px >> 5) & 0x3Fu);
            uint8_t b5 = (uint8_t)(px & 0x1Fu);
            out[i * 3u] = (uint8_t)((r5 << 3) | (r5 >> 2));
            out[i * 3u + 1u] = (uint8_t)((g6 << 2) | (g6 >> 4));
            out[i * 3u + 2u] = (uint8_t)((b5 << 3) | (b5 >> 2));
        } else {
            out[i * 2u] = (uint8_t)(px & 0xFFu);
            out[i * 2u + 1u] = (uint8_t)(px >> 8);
        }
    }
    bool ok = true;
    if (as_ppm) {
        ok = fprintf(fp, "P6\n%d %d\n255\n", SIM_SCREEN_W, SIM_SCREEN_H) > 0;
    }
    ok = ok && fwrite(out, 1, out_bytes, fp) == out_bytes;
    free(out);
    if (fclose(fp) != 0) {
        ok = false;
    }
    if (!ok) {
        sim_fatal("写输出文件失败：%s", path);
    }
    return as_ppm ? "ppm" : "rgb565le";
}

static void sim_print_usage(const char *prog) {
    fprintf(stderr,
            "用法：\n"
            "  %s --scene <场景名> --out <输出文件> [--canvas <画布文件>] [--lang zh|en]\n"
            "      [--settle-ms <毫秒>] [--verbose]\n"
            "  %s --list-scenes\n"
            "\n"
            "选项：\n"
            "  --scene <场景名>     要渲染的场景，每次运行只渲染一个\n"
            "  --out <输出文件>     以 .ppm 结尾时输出 PPM 图片，否则输出原始 RGB565（小端）\n"
            "  --canvas <画布文件>  主页形象画布，466x466 原始 RGB565（小端）；不给则用内置渐变图\n"
            "  --lang zh|en         覆盖场景自带的界面语言\n"
            "  --settle-ms <毫秒>   覆盖场景动作之后的落定时间，用来截取动画中间帧\n"
            "  --verbose            同时打印固件“信息”级日志与桩调用跟踪\n"
            "  --list-scenes        列出全部场景（每行：场景名、制表符、中文说明）\n",
            prog, prog);
}

int main(int argc, char **argv) {
    const char *scene_name = NULL;
    const char *out_path = NULL;
    const char *canvas_path = NULL;
    const char *lang_override = NULL;
    long settle_override = -1;
    bool list_scenes = false;

    for (int i = 1; i < argc; ++i) {
        const char *arg = argv[i];
        bool has_value = (i + 1 < argc);
        if (strcmp(arg, "--list-scenes") == 0) {
            list_scenes = true;
        } else if (strcmp(arg, "--verbose") == 0) {
            s_verbose = true;
        } else if (strcmp(arg, "--help") == 0 || strcmp(arg, "-h") == 0) {
            sim_print_usage(argv[0]);
            return 0;
        } else if (strcmp(arg, "--scene") == 0 && has_value) {
            scene_name = argv[++i];
        } else if (strcmp(arg, "--out") == 0 && has_value) {
            out_path = argv[++i];
        } else if (strcmp(arg, "--canvas") == 0 && has_value) {
            canvas_path = argv[++i];
        } else if (strcmp(arg, "--lang") == 0 && has_value) {
            lang_override = argv[++i];
        } else if (strcmp(arg, "--settle-ms") == 0 && has_value) {
            char *end = NULL;
            settle_override = strtol(argv[++i], &end, 10);
            if (!end || *end != '\0' || settle_override < 0 || settle_override > 600000) {
                fprintf(stderr, "[界面预览器] 错误：--settle-ms 需要 0 到 600000 之间的整数\n");
                return 2;
            }
        } else {
            fprintf(stderr, "[界面预览器] 错误：无法识别的参数或缺少取值：%s\n\n", arg);
            sim_print_usage(argv[0]);
            return 2;
        }
    }

    if (list_scenes) {
        for (size_t i = 0; i < SIM_SCENE_COUNT; ++i) {
            printf("%s\t%s\n", k_scenes[i].name, k_scenes[i].desc);
        }
        return 0;
    }
    if (!scene_name || !out_path) {
        fprintf(stderr, "[界面预览器] 错误：必须同时给出 --scene 与 --out\n\n");
        sim_print_usage(argv[0]);
        return 2;
    }
    const sim_scene_t *scene = sim_find_scene(scene_name);
    if (!scene) {
        fprintf(stderr, "[界面预览器] 错误：没有名为 %s 的场景，可用场景：", scene_name);
        for (size_t i = 0; i < SIM_SCENE_COUNT; ++i) {
            fprintf(stderr, "%s%s", i == 0 ? "" : "、", k_scenes[i].name);
        }
        fputc('\n', stderr);
        return 2;
    }
    bool lang_en = scene->lang_en;
    if (lang_override) {
        if (strcmp(lang_override, "en") == 0) {
            lang_en = true;
        } else if (strcmp(lang_override, "zh") == 0) {
            lang_en = false;
        } else {
            fprintf(stderr, "[界面预览器] 错误：--lang 只接受 zh 或 en\n");
            return 2;
        }
    }
    s_active_scene_name = scene->name;
    sim_install_crash_handlers();

    /* 1. 启动 LVGL，接入模拟时钟与日志回调 */
    lv_init();
    lv_tick_set_cb(sim_lv_tick_cb);
    lv_log_register_print_cb(sim_lv_log_cb);

    /* 2. 按真机 app_main 的顺序启动：界面核心状态机、板级显示、已保存的设置、形象、界面 */
    botbod_ui_early_init();
    botbod_ui_core_reset();
    botbod_net_prepare_prov_early();
    s_last_activity_ms = (int64_t)s_now_ms;
    if (botbod_board_init() != ESP_OK) {
        sim_fatal("板级初始化桩返回失败");
    }
    /* 英文与 80 MHz 试运行场景需在界面初始化之前设好状态，与真机默认 80 MHz 冷启一致 */
    s_lang_en = lang_en;
    s_trial_80mhz = scene->trial_80mhz;
    s_qspi_mhz = 80u;
    botbod_i18n_set_lang(lang_en ? BOTBOD_LANG_EN : BOTBOD_LANG_ZH_CN);
    botbod_ui_set_lang_en(lang_en);
    botbod_avatar_init("starling-fluff");
    botbod_wardrobe_init();
    sim_load_canvas(canvas_path);
    botbod_ui_menu_init(s_canvas_buf, SIM_SCREEN_W, SIM_SCREEN_H);

    /* 3. 推进约 800 毫秒；其间注入智能体清单，模拟连上中枢后收到的智能体列表 */
    sim_advance(SIM_BOOT_MS);
    sim_inject_bot_list();
    sim_advance(SIM_WARMUP_MS);

    /* 4. 执行场景动作，再推进一段时间让动画落定 */
    scene->action();
    sim_advance(settle_override >= 0 ? (uint32_t)settle_override : scene->settle_ms);

    /* 5. 若主页处于回复微缩托底态，先用与真机同源的 2x2 盒滤算法生成微缩精灵画布，再刷新整帧对象树并叠画顶部极光柔光晕与变装层 */
    if (botbod_ui_menu_is_main_page()) {
        sim_apply_mini_avatar_canvas();
        lv_obj_invalidate(lv_screen_active());
    }
    lv_refr_now(NULL);
    if (botbod_ui_menu_is_main_page() && botbod_wardrobe_prepare_frame(0, s_now_ms)) {
        for (int32_t y0 = 0; y0 < SIM_SCREEN_H; y0 += 32) {
            int32_t y1 = y0 + 31;
            if (y1 >= SIM_SCREEN_H) y1 = SIM_SCREEN_H - 1;
            if (botbod_wardrobe_stripe_needs_overlay(y0, y1)) {
                botbod_wardrobe_overlay_stripe(
                    s_framebuf + (size_t)y0 * (size_t)SIM_SCREEN_W,
                    SIM_SCREEN_W, y0, y1);
            }
        }
    }
    if (botbod_ui_menu_is_main_page() && s_last_reply_chrome_vis && s_last_reply_chrome_opa > 0u) {
        sim_draw_reply_chrome(s_framebuf);
    }
    sim_check_glyphs(lv_screen_active());
    sim_check_glyphs(lv_layer_top());
    sim_check_glyphs(lv_layer_sys());
    sim_report_missing_glyphs();
    if (s_display_lock_depth != 0) {
        sim_warn("显示锁还有 %d 层没有释放；真机上这会让 LVGL 任务一直拿不到锁而停止刷新",
                 s_display_lock_depth);
    }
    if (s_avatar_read_depth != 0) {
        sim_warn("形象显示读锁还有 %d 层没有释放；真机上这会导致切 3D 等待超时",
                 s_avatar_read_depth);
    }
    if (s_lv_folded_count > 0) {
        fprintf(stderr, "[界面预览器] 另有 %u 条重复的 LVGL 日志已折叠\n", s_lv_folded_count);
    }
    const char *format = sim_write_frame(out_path);

    /* 6. 标准输出给构建脚本一份逐行“键=值”的摘要 */
    printf("scene=%s\n", scene->name);
    printf("out=%s\n", out_path);
    printf("format=%s\n", format);
    printf("width=%d\n", SIM_SCREEN_W);
    printf("height=%d\n", SIM_SCREEN_H);
    printf("flush_count=%u\n", s_flush_count);
    printf("missing_glyphs=%zu\n", s_missing_count);
    printf("lvgl_warnings=%u\n", s_lv_warn_count);
    printf("lvgl_errors=%u\n", s_lv_error_count);
    return 0;
}
