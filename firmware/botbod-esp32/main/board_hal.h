/*
 * Copyright (c) BotBod Contributors
 * SPDX-License-Identifier: Apache-2.0
 */

#pragma once

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#include "esp_err.h"
#include "lvgl.h"

#ifdef __cplusplus
extern "C" {
#endif

typedef struct {
    const char *board_id;
    const char *model_name;
    uint16_t screen_w;
    uint16_t screen_h;
    bool round_screen;
    bool has_touch;
    bool has_audio;
} botbod_board_info_t;

const botbod_board_info_t *botbod_board_info(void);
esp_err_t botbod_board_init(void);
lv_display_t *botbod_board_display(void);
bool botbod_board_display_lock(uint32_t timeout_ms);
void botbod_board_display_unlock(void);

/* 显示亮度（10..100）与自动熄屏休眠控制 */
esp_err_t botbod_board_set_brightness(int percent);
int botbod_board_get_brightness(void);
esp_err_t botbod_board_set_display_sleep(bool asleep);
bool botbod_board_is_display_asleep(void);

/* 轮询物理按键边沿事件，返回 BOTBOD_BTN_* 位掩码 */
uint32_t botbod_board_poll_buttons(void);

/* 音频采集、播放与全部外设调参（16 kHz 单声道 16-bit PCM，下行自动适配采样率） */
esp_err_t botbod_board_audio_open(uint32_t sample_rate_hz);
int botbod_board_audio_read(int16_t *pcm_out, size_t max_samples);
/* 实时语音通话播报期无污染排空 I2S RX 硬件缓冲：不改写全局对口型音量，避免恢复瞬间读出陈旧回声 */
int botbod_board_audio_drain_rx(int16_t *pcm_scratch, size_t max_samples);
/* 空闲环境声响无污染探测：只计算窗口归一化有效值与瞬时峰值，不改写全局对口型音量 */
int botbod_board_audio_probe_ambient(int16_t *pcm_out, size_t max_samples,
                                     float *out_rms, float *out_peak);
int botbod_board_audio_write(const int16_t *pcm_in, size_t sample_count);
int botbod_board_audio_write_rate(const int16_t *pcm_in, size_t sample_count,
                                  uint32_t sample_rate_hz);
void botbod_board_set_volume(int percent);
int botbod_board_get_volume(void);
void botbod_board_set_speaker_enabled(bool enabled);
bool botbod_board_get_speaker_enabled(void);
void botbod_board_set_mic_gain(int gain_db);
int botbod_board_get_mic_gain(void);
void botbod_board_set_mic_muted(bool muted);
bool botbod_board_get_mic_muted(void);

/* 获取近期音频输入/输出瞬时能量（0.0..1.0），用于 30 FPS 实时对口型 */
float botbod_board_get_audio_level(void);
/* 获取扬声器最近一次写入非零有效音频的单调毫秒时间戳（无发声或已清除时返回负值） */
int64_t botbod_board_get_last_speaker_write_ms(void);
/* 判断扬声器在最近 window_ms 毫秒内是否发声（供环境声响惊觉避让与实时语音防回声门控） */
bool botbod_board_is_speaker_recent(int64_t window_ms);
/* 按键瞬时打断清队时清除扬声器近期发声时间戳，避免被残留尾迹拉长防回声窗口 */
void botbod_board_clear_speaker_recent(void);

#ifdef __cplusplus
}
#endif
