/*
 * Copyright (c) BotBod Contributors
 * BotBod SF32LB52 六轴 IMU 180°/360° 重力与陀螺仪双重实证翻转引擎实现
 * - 平时所有小幅倾斜、斜拿、俯仰与普通抖动完全静默不触发；
 * - 仅在满足以下三类完整翻转之一时触发专属二段彩蛋动效：
 *   1) 正面翻扣 180° 朝下后再翻回正面完成 360° 整圈翻转；
 *   2) 竖拿/斜拿在屏幕平面内上下倒转 180°（重力面内掉头且绕法线净转 >=120°）；
 *   3) 桌面平放绕法线水平拧转满一整圈 360°（>=310°）。
 * SPDX-License-Identifier: Apache-2.0
 */

#include "botbod_sf32_imu.h"

#include <math.h>
#include <stddef.h>
#include <string.h>

static void reset_tracking(botbod_sf32_imu_engine_t *eng, int64_t now_ms, bool drop_anchor) {
    eng->rot_tracking = false;
    eng->rot_x_deg = 0.0f;
    eng->rot_y_deg = 0.0f;
    eng->rot_z_deg = 0.0f;
    eng->quiet_since_ms = now_ms;
    if (drop_anchor) {
        eng->anchor_valid = false;
    }
}

void botbod_sf32_imu_engine_init(botbod_sf32_imu_engine_t *eng, int64_t now_ms) {
    if (!eng) return;
    memset(eng, 0, sizeof(*eng));
    eng->az_g = 1.0f;
    eng->gravity_mag = 1.0f;
    eng->anchor_uz = 1.0f;
    eng->last_sample_ms = now_ms;
    eng->last_motion_ms = now_ms;
    eng->quiet_since_ms = now_ms;
    eng->last_flip_ms = now_ms - 10000LL;
    eng->last_trigger_kind = "none";
}

void botbod_sf32_imu_engine_reset(botbod_sf32_imu_engine_t *eng, int64_t now_ms, bool drop_bias) {
    if (!eng) return;
    reset_tracking(eng, now_ms, true);
    eng->facedown_armed = false;
    eng->last_sample_ms = now_ms;
    if (drop_bias) {
        eng->gyro_bias_inited = false;
    }
}

bool botbod_sf32_imu_engine_step(botbod_sf32_imu_engine_t *eng, int64_t now_ms,
                                 float ax_g, float ay_g, float az_g,
                                 float gx_raw_dps, float gy_raw_dps, float gz_raw_dps) {
    if (!eng) return false;
    int64_t dt_ms = now_ms - eng->last_sample_ms;
    if (dt_ms <= 0) dt_ms = 16;
    if (dt_ms > 50) dt_ms = 50;
    eng->last_sample_ms = now_ms;
    float dt = (float)dt_ms * 1e-3f;

    float acc_mag = sqrtf(ax_g * ax_g + ay_g * ay_g + az_g * az_g);
    float raw_gyr_mag =
        sqrtf(gx_raw_dps * gx_raw_dps + gy_raw_dps * gy_raw_dps + gz_raw_dps * gz_raw_dps);

    /* 1. 芯片个体重力基准模长与静止陀螺仪零偏慢自校准 */
    if (!eng->gravity_inited && acc_mag > 0.65f && acc_mag < 1.35f) {
        eng->gravity_mag = acc_mag;
        eng->gravity_inited = true;
    } else if (eng->gravity_inited && raw_gyr_mag < 12.0f &&
               fabsf(acc_mag - eng->gravity_mag) < 0.08f) {
        eng->gravity_mag += (acc_mag - eng->gravity_mag) * (dt * 0.25f);
        if (eng->gravity_mag < 0.78f) eng->gravity_mag = 0.78f;
        if (eng->gravity_mag > 1.22f) eng->gravity_mag = 1.22f;
    }

    if (!eng->gyro_bias_inited && raw_gyr_mag < 12.0f) {
        eng->gyro_bias_x = gx_raw_dps;
        eng->gyro_bias_y = gy_raw_dps;
        eng->gyro_bias_z = gz_raw_dps;
        eng->gyro_bias_inited = true;
    } else if (eng->gyro_bias_inited && raw_gyr_mag < 10.0f &&
               fabsf(acc_mag - eng->gravity_mag) < 0.06f) {
        float k = dt * 0.55f;
        eng->gyro_bias_x += (gx_raw_dps - eng->gyro_bias_x) * k;
        eng->gyro_bias_y += (gy_raw_dps - eng->gyro_bias_y) * k;
        eng->gyro_bias_z += (gz_raw_dps - eng->gyro_bias_z) * k;
    }

    float gx = gx_raw_dps - eng->gyro_bias_x;
    float gy = gy_raw_dps - eng->gyro_bias_y;
    float gz = gz_raw_dps - eng->gyro_bias_z;
    float gyr_mag = sqrtf(gx * gx + gy * gy + gz * gz);
    float dyn_g = fabsf(acc_mag - eng->gravity_mag);

    float inv_mag = (acc_mag > 0.35f) ? (1.0f / acc_mag) : 0.0f;
    float ux = ax_g * inv_mag;
    float uy = ay_g * inv_mag;
    float uz = az_g * inv_mag;
    bool grav_valid = (acc_mag > 0.55f && acc_mag < 1.55f);

    if (gyr_mag > 18.0f || dyn_g > 0.08f) {
        eng->last_motion_ms = now_ms;
    }

    const bool cooldown_ok = (now_ms - eng->last_flip_ms) >= 3200LL;
    bool flip_triggered = false;
    const char *trigger_kind = NULL;

    /* 翻扣武装超时解除（扣放超过 4.5s 自动清零） */
    if (eng->facedown_armed && (now_ms - eng->facedown_armed_ms) > 4500LL) {
        eng->facedown_armed = false;
        reset_tracking(eng, now_ms, true);
    }

    /* 通道一收尾：翻扣 180° 朝下后再翻回正面完成 360° 整圈翻转 */
    if (eng->facedown_armed && grav_valid && uz > 0.42f) {
        eng->facedown_armed = false;
        if (cooldown_ok) {
            flip_triggered = true;
            trigger_kind = "flip360_face";
        }
        reset_tracking(eng, now_ms, true);
    }

    if (!flip_triggered) {
        bool is_quiet = (gyr_mag < 20.0f && dyn_g < 0.12f);
        if (!is_quiet) {
            eng->quiet_since_ms = now_ms;
        }
        int64_t quiet_ms = now_ms - eng->quiet_since_ms;

        if (!eng->rot_tracking) {
            if (!eng->facedown_armed && grav_valid && quiet_ms >= 300LL) {
                if (!eng->anchor_valid) {
                    eng->anchor_ux = ux;
                    eng->anchor_uy = uy;
                    eng->anchor_uz = uz;
                    eng->anchor_valid = true;
                } else {
                    float a = dt * 2.5f;
                    eng->anchor_ux += (ux - eng->anchor_ux) * a;
                    eng->anchor_uy += (uy - eng->anchor_uy) * a;
                    eng->anchor_uz += (uz - eng->anchor_uz) * a;
                    float an = sqrtf(eng->anchor_ux * eng->anchor_ux +
                                     eng->anchor_uy * eng->anchor_uy +
                                     eng->anchor_uz * eng->anchor_uz);
                    if (an > 0.2f) {
                        eng->anchor_ux /= an;
                        eng->anchor_uy /= an;
                        eng->anchor_uz /= an;
                    }
                }
            }
            if (eng->anchor_valid && !eng->facedown_armed && gyr_mag >= 30.0f) {
                eng->rot_tracking = true;
                eng->rot_start_ms = now_ms;
                eng->rot_x_deg = gx * dt;
                eng->rot_y_deg = gy * dt;
                eng->rot_z_deg = gz * dt;
            }
        } else {
            eng->rot_x_deg += gx * dt;
            eng->rot_y_deg += gy * dt;
            eng->rot_z_deg += gz * dt;

            float rot_xy_deg = hypotf(eng->rot_x_deg, eng->rot_y_deg);
            float abs_rot_z = fabsf(eng->rot_z_deg);

            /* 通道一武装：正面翻扣至背面朝上 */
            if (grav_valid && eng->anchor_uz > 0.25f && uz < -0.55f && rot_xy_deg >= 115.0f) {
                eng->facedown_armed = true;
                eng->facedown_armed_ms = now_ms;
                reset_tracking(eng, now_ms, false);
            }
            /* 通道二：竖拿/斜拿在屏幕面内倒转 180° */
            else if (cooldown_ok && grav_valid && uz > -0.45f && abs_rot_z >= 120.0f) {
                float p0 = hypotf(eng->anchor_ux, eng->anchor_uy);
                float p1 = hypotf(ux, uy);
                if (p0 >= 0.30f && p1 >= 0.30f) {
                    float cos2d = (eng->anchor_ux * ux + eng->anchor_uy * uy) / (p0 * p1);
                    if (cos2d <= -0.75f) {
                        flip_triggered = true;
                        trigger_kind = "invert180_plane";
                        reset_tracking(eng, now_ms, true);
                    }
                }
            }
            /* 通道三：桌面平放绕屏幕法线水平旋转 360° */
            if (!flip_triggered && eng->rot_tracking && cooldown_ok && grav_valid &&
                eng->anchor_uz > 0.80f && uz > 0.75f && abs_rot_z >= 310.0f) {
                flip_triggered = true;
                trigger_kind = "spin360_flat";
                reset_tracking(eng, now_ms, true);
            }

            if (!flip_triggered && eng->rot_tracking &&
                ((now_ms - eng->rot_start_ms) > 3200LL || quiet_ms >= 450LL)) {
                reset_tracking(eng, now_ms, true);
            }
        }
    }

    eng->ax_g = ax_g;
    eng->ay_g = ay_g;
    eng->az_g = az_g;
    eng->gx_dps = gx;
    eng->gy_dps = gy;
    eng->gz_dps = gz;

    if (flip_triggered) {
        eng->last_flip_ms = now_ms;
        eng->flip_count++;
        eng->last_trigger_kind = trigger_kind ? trigger_kind : "flip";
    }
    return flip_triggered;
}
