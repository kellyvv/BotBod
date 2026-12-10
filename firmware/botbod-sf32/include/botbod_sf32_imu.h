/*
 * Copyright (c) BotBod Contributors
 * BotBod SF32LB52 六轴 IMU 180°/360° 重力与陀螺仪双重实证翻转引擎（硬件无关算法核）
 * SPDX-License-Identifier: Apache-2.0
 */

#pragma once

#include <stdbool.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

typedef struct {
    float ax_g;
    float ay_g;
    float az_g;
    float gx_dps;
    float gy_dps;
    float gz_dps;

    float gravity_mag;
    bool gravity_inited;
    float gyro_bias_x;
    float gyro_bias_y;
    float gyro_bias_z;
    bool gyro_bias_inited;

    float anchor_ux;
    float anchor_uy;
    float anchor_uz;
    bool anchor_valid;

    bool rot_tracking;
    int64_t rot_start_ms;
    float rot_x_deg;
    float rot_y_deg;
    float rot_z_deg;
    int64_t quiet_since_ms;

    bool facedown_armed;
    int64_t facedown_armed_ms;

    int64_t last_sample_ms;
    int64_t last_motion_ms;
    int64_t last_flip_ms;
    uint32_t flip_count;
    const char *last_trigger_kind;
} botbod_sf32_imu_engine_t;

void botbod_sf32_imu_engine_init(botbod_sf32_imu_engine_t *eng, int64_t now_ms);
void botbod_sf32_imu_engine_reset(botbod_sf32_imu_engine_t *eng, int64_t now_ms, bool drop_bias);

/*
 * 馈入一帧六轴样本（加速度单位 g，角速度单位 deg/s），返回本次是否触发 180°/360° 翻转彩蛋。
 */
bool botbod_sf32_imu_engine_step(botbod_sf32_imu_engine_t *eng, int64_t now_ms,
                                 float ax_g, float ay_g, float az_g,
                                 float gx_raw_dps, float gy_raw_dps, float gz_raw_dps);

#ifdef __cplusplus
}
#endif
