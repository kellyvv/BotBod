/*
 * Copyright (c) BotBod Contributors
 * 微雪 ESP32-S3-Touch-AMOLED-1.75C 板载 QMI8658 六轴 IMU 180°/360° 重力+陀螺仪翻转检测引擎
 * - 复用共享 I2C 总线（GPIO14/15，自动探测 0x6B / 0x6A，校验 WHO_AM_I == 0x05）
 * - 零额外线程栈、零内部 DRAM 增量：由 Core 0 形象渲染节拍每 ~16ms 轻量无阻塞采样（~360us）
 * - 平时所有小幅倾斜、斜拿、俯仰与普通抖动完全静默不触发；
 * - 仅当重力方向与陀螺仪净转角双重实证发生 180° 完全倒置或 360° 整圈翻转时，触发专属 60 FPS 彩蛋动效：
 *   1) 屏幕正面翻扣 180°（朝下）并翻回正面（完成 360° 翻转回到眼前）瞬间触发；
 *   2) 竖拿/斜拿状态下在屏幕平面内上下倒转 180°（面内重力掉头且绕法线净转 >=120°）立刻触发；
 *   3) 桌面平放状态下水平绕中心拧转满一整圈 360°（绕法线净转 >=310°）触发。
 * SPDX-License-Identifier: Apache-2.0
 */

#include "botbod_app_shared.h"

#include <math.h>
#include <stdatomic.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "bsp/esp-bsp.h"
#include "driver/i2c_master.h"
#include "esp_log.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/portmacro.h"

static const char *TAG = "botbod.imu";

/* QMI8658 官方寄存器定义 */
#define QMI8658_ADDR_PRIMARY    0x6Bu
#define QMI8658_ADDR_ALT        0x6Au
#define QMI8658_REG_WHO_AM_I    0x00u
#define QMI8658_REG_REVISION    0x01u
#define QMI8658_REG_CTRL1       0x02u
#define QMI8658_REG_CTRL2       0x03u
#define QMI8658_REG_CTRL3       0x04u
#define QMI8658_REG_CTRL5       0x06u
#define QMI8658_REG_CTRL7       0x08u
#define QMI8658_REG_AX_L        0x35u
#define QMI8658_WHO_AM_I_VAL    0x05u

/* 量程换算系数：CTRL2=0x25 (±8g, 250Hz -> 4096 LSB/g), CTRL3=0x55 (±512dps, 250Hz -> 64 LSB/dps) */
#define QMI8658_ACC_SCALE_G     (1.0f / 4096.0f)
#define QMI8658_GYR_SCALE_DPS   (1.0f / 64.0f)

static i2c_master_dev_handle_t s_imu_dev = NULL;
static bool s_imu_ready = false;
static uint8_t s_imu_addr = 0u;
static uint8_t s_imu_who = 0u;
static uint8_t s_imu_rev = 0u;
static bool s_imu_asleep = false;

static portMUX_TYPE s_imu_mux = portMUX_INITIALIZER_UNLOCKED;

/* 实时六轴原始读数与芯片自校准状态 */
static float s_ax_g = 0.0f;
static float s_ay_g = 0.0f;
static float s_az_g = 1.0f;
static float s_gx_dps = 0.0f;
static float s_gy_dps = 0.0f;
static float s_gz_dps = 0.0f;

static float s_gravity_mag = 1.0f;
static bool s_gravity_inited = false;
static float s_gyro_bias_x = 0.0f;
static float s_gyro_bias_y = 0.0f;
static float s_gyro_bias_z = 0.0f;
static bool s_gyro_bias_inited = false;

/* 坐标无关的三维锚点与 180°/360° 翻转追踪状态机 */
static float s_anchor_ux = 0.0f;
static float s_anchor_uy = 0.0f;
static float s_anchor_uz = 1.0f;
static bool s_anchor_valid = false;

static bool s_rot_tracking = false;
static int64_t s_rot_start_ms = 0;
static float s_rot_x_deg = 0.0f;
static float s_rot_y_deg = 0.0f;
static float s_rot_z_deg = 0.0f;
static int64_t s_quiet_since_ms = 0;

static bool s_facedown_armed = false;
static int64_t s_facedown_armed_ms = 0;

static int64_t s_last_poll_us = 0;
static int64_t s_last_motion_ms = 0;
static int64_t s_last_flip_ms = -10000;
static int64_t s_last_startle_ms = -10000;
static int64_t s_shake_peak_ms = -10000;
static int8_t s_shake_peak_sign = 0;
static uint32_t s_flip_count = 0u;
static uint32_t s_startle_count = 0u;
static uint32_t s_read_errors = 0u;
static const char *s_last_trigger_kind = "none";

static esp_err_t qmi_write_reg(uint8_t reg, uint8_t val) {
    if (!s_imu_dev) {
        return ESP_ERR_INVALID_STATE;
    }
    uint8_t buf[2] = {reg, val};
    return i2c_master_transmit(s_imu_dev, buf, sizeof(buf), 20);
}

static esp_err_t qmi_read_regs(uint8_t start_reg, uint8_t *dst, size_t len) {
    if (!s_imu_dev || !dst || len == 0u) {
        return ESP_ERR_INVALID_ARG;
    }
    return i2c_master_transmit_receive(s_imu_dev, &start_reg, 1u, dst, len, 20);
}

static void reset_tracking_state(int64_t now_ms, bool drop_anchor) {
    s_rot_tracking = false;
    s_rot_x_deg = 0.0f;
    s_rot_y_deg = 0.0f;
    s_rot_z_deg = 0.0f;
    s_quiet_since_ms = now_ms;
    if (drop_anchor) {
        s_anchor_valid = false;
    }
}

bool botbod_imu_init(void) {
    if (s_imu_ready) {
        return true;
    }
    i2c_master_bus_handle_t bus = bsp_i2c_get_handle();
    if (!bus) {
        ESP_LOGW(TAG, "未获取到共享 I2C 总线，跳过 QMI8658 初始化");
        return false;
    }

    static const uint8_t k_addrs[2] = {QMI8658_ADDR_PRIMARY, QMI8658_ADDR_ALT};
    uint8_t found_addr = 0u;
    for (size_t i = 0; i < 2u; ++i) {
        if (i2c_master_probe(bus, k_addrs[i], 30) == ESP_OK) {
            found_addr = k_addrs[i];
            break;
        }
    }
    if (found_addr == 0u) {
        ESP_LOGI(TAG, "共享 I2C 总线未探测到 QMI8658（0x6B/0x6A），保持稳正待机");
        return false;
    }

    i2c_device_config_t dev_cfg = {
        .dev_addr_length = I2C_ADDR_BIT_LEN_7,
        .device_address = found_addr,
        .scl_speed_hz = 400000,
    };
    esp_err_t err = i2c_master_bus_add_device(bus, &dev_cfg, &s_imu_dev);
    if (err != ESP_OK || !s_imu_dev) {
        ESP_LOGW(TAG, "挂载 QMI8658 I2C 设备失败 (%s)", esp_err_to_name(err));
        return false;
    }

    uint8_t id_buf[2] = {0u, 0u};
    err = qmi_read_regs(QMI8658_REG_WHO_AM_I, id_buf, sizeof(id_buf));
    if (err != ESP_OK || id_buf[0] != QMI8658_WHO_AM_I_VAL) {
        ESP_LOGW(TAG, "地址 0x%02X WHO_AM_I=0x%02X 非 QMI8658 (err=%s)",
                 found_addr, id_buf[0], esp_err_to_name(err));
        i2c_master_bus_rm_device(s_imu_dev);
        s_imu_dev = NULL;
        return false;
    }

    /* 配置地址自增、±8g/250Hz 加速度计、±512dps/250Hz 陀螺仪、硬件低通滤波并启动六轴采样 */
    if (qmi_write_reg(QMI8658_REG_CTRL1, 0x60u) != ESP_OK ||
        qmi_write_reg(QMI8658_REG_CTRL2, 0x25u) != ESP_OK ||
        qmi_write_reg(QMI8658_REG_CTRL3, 0x55u) != ESP_OK ||
        qmi_write_reg(QMI8658_REG_CTRL5, 0x11u) != ESP_OK ||
        qmi_write_reg(QMI8658_REG_CTRL7, 0x03u) != ESP_OK) {
        ESP_LOGW(TAG, "配置 QMI8658 寄存器失败");
        i2c_master_bus_rm_device(s_imu_dev);
        s_imu_dev = NULL;
        return false;
    }

    s_imu_addr = found_addr;
    s_imu_who = id_buf[0];
    s_imu_rev = id_buf[1];
    s_imu_asleep = false;
    s_last_poll_us = esp_timer_get_time();
    int64_t now_ms = s_last_poll_us / 1000LL;
    s_last_motion_ms = now_ms;
    s_quiet_since_ms = now_ms;
    s_facedown_armed = false;
    s_anchor_valid = false;
    s_imu_ready = true;
    ESP_LOGI(TAG, "QMI8658 六轴翻转引擎就绪 (addr=0x%02X, who=0x%02X, rev=0x%02X, 仅 180°/360° 翻转触发)",
             s_imu_addr, s_imu_who, s_imu_rev);
    return true;
}

bool botbod_imu_is_ready(void) {
    return s_imu_ready;
}

void botbod_imu_set_sleep(bool asleep) {
    if (!s_imu_ready || !s_imu_dev || s_imu_asleep == asleep) {
        return;
    }
    s_imu_asleep = asleep;
    /* 熄屏休眠关闭六轴采样降功耗，亮屏瞬间无缝恢复并重锚定姿势 */
    (void)qmi_write_reg(QMI8658_REG_CTRL7, asleep ? 0x00u : 0x03u);
    if (!asleep) {
        s_last_poll_us = esp_timer_get_time();
        int64_t now_ms = s_last_poll_us / 1000LL;
        reset_tracking_state(now_ms, true);
        s_facedown_armed = false;
    }
}

void botbod_imu_poll(void) {
    if (!s_imu_ready || s_imu_asleep) {
        return;
    }
    int64_t now_us = esp_timer_get_time();
    int64_t dt_us = now_us - s_last_poll_us;
    if (dt_us < 14000LL) {
        return;
    }
    s_last_poll_us = now_us;
    float dt = (float)dt_us * 1e-6f;
    if (dt < 0.005f) dt = 0.005f;
    if (dt > 0.050f) dt = 0.050f;
    int64_t now_ms = now_us / 1000LL;

    uint8_t raw[12];
    if (qmi_read_regs(QMI8658_REG_AX_L, raw, sizeof(raw)) != ESP_OK) {
        s_read_errors++;
        return;
    }

    int16_t rx = (int16_t)((uint16_t)raw[0] | ((uint16_t)raw[1] << 8));
    int16_t ry = (int16_t)((uint16_t)raw[2] | ((uint16_t)raw[3] << 8));
    int16_t rz = (int16_t)((uint16_t)raw[4] | ((uint16_t)raw[5] << 8));
    int16_t gx_i = (int16_t)((uint16_t)raw[6] | ((uint16_t)raw[7] << 8));
    int16_t gy_i = (int16_t)((uint16_t)raw[8] | ((uint16_t)raw[9] << 8));
    int16_t gz_i = (int16_t)((uint16_t)raw[10] | ((uint16_t)raw[11] << 8));

    float ax = (float)rx * QMI8658_ACC_SCALE_G;
    float ay = (float)ry * QMI8658_ACC_SCALE_G;
    float az = (float)rz * QMI8658_ACC_SCALE_G;
    float gx_raw = (float)gx_i * QMI8658_GYR_SCALE_DPS;
    float gy_raw = (float)gy_i * QMI8658_GYR_SCALE_DPS;
    float gz_raw = (float)gz_i * QMI8658_GYR_SCALE_DPS;

    /* 1. 芯片个体重力基准模长与静止陀螺仪零偏慢自校准 */
    float acc_mag = sqrtf(ax * ax + ay * ay + az * az);
    float raw_gyr_mag = sqrtf(gx_raw * gx_raw + gy_raw * gy_raw + gz_raw * gz_raw);
    if (!s_gravity_inited && acc_mag > 0.65f && acc_mag < 1.35f) {
        s_gravity_mag = acc_mag;
        s_gravity_inited = true;
    } else if (s_gravity_inited && raw_gyr_mag < 12.0f && fabsf(acc_mag - s_gravity_mag) < 0.08f) {
        s_gravity_mag += (acc_mag - s_gravity_mag) * (dt * 0.25f);
        if (s_gravity_mag < 0.78f) s_gravity_mag = 0.78f;
        if (s_gravity_mag > 1.22f) s_gravity_mag = 1.22f;
    }

    if (!s_gyro_bias_inited && raw_gyr_mag < 12.0f) {
        s_gyro_bias_x = gx_raw;
        s_gyro_bias_y = gy_raw;
        s_gyro_bias_z = gz_raw;
        s_gyro_bias_inited = true;
    } else if (s_gyro_bias_inited && raw_gyr_mag < 10.0f && fabsf(acc_mag - s_gravity_mag) < 0.06f) {
        float k = dt * 0.55f;
        s_gyro_bias_x += (gx_raw - s_gyro_bias_x) * k;
        s_gyro_bias_y += (gy_raw - s_gyro_bias_y) * k;
        s_gyro_bias_z += (gz_raw - s_gyro_bias_z) * k;
    }

    float gx = gx_raw - s_gyro_bias_x;
    float gy = gy_raw - s_gyro_bias_y;
    float gz = gz_raw - s_gyro_bias_z;
    float gyr_mag = sqrtf(gx * gx + gy * gy + gz * gz);
    float dyn_g = fabsf(acc_mag - s_gravity_mag);

    /* 归一化单位重力方向向量（仅在非剧烈线性冲击时有效） */
    float inv_mag = (acc_mag > 0.35f) ? (1.0f / acc_mag) : 0.0f;
    float ux = ax * inv_mag;
    float uy = ay * inv_mag;
    float uz = az * inv_mag;
    bool grav_valid = (acc_mag > 0.55f && acc_mag < 1.55f);

    if (gyr_mag > 18.0f || dyn_g > 0.08f) {
        s_last_motion_ms = now_ms;
    }

    /* 2. 三维重力和陀螺仪双重实证：180°/360° 翻转彩蛋 + 明显拍击/来回轻晃惊觉 */
    const bool cooldown_ok = (now_ms - s_last_flip_ms) >= 3200LL;
    bool flip_triggered = false;
    bool startle_triggered = false;
    const char *trigger_kind = NULL;

    /* 2A. 翻扣武装超时清理（扣放桌上超过 4.5 秒自动解除，不误触发） */
    if (s_facedown_armed && (now_ms - s_facedown_armed_ms) > 4500LL) {
        s_facedown_armed = false;
        reset_tracking_state(now_ms, true);
    }

    /* 2B. 若此前已完成 180° 倒扣朝下，现在重新翻回正面（完成 360° 翻转）-> 瞬间触发！ */
    if (s_facedown_armed && grav_valid && uz > 0.42f) {
        s_facedown_armed = false;
        if (cooldown_ok) {
            flip_triggered = true;
            trigger_kind = "flip360_face";
        }
        reset_tracking_state(now_ms, true);
    }

    if (!flip_triggered) {
        bool is_quiet = (gyr_mag < 20.0f && dyn_g < 0.12f);
        if (!is_quiet) {
            s_quiet_since_ms = now_ms;
        }
        int64_t quiet_ms = now_ms - s_quiet_since_ms;

        if (!s_rot_tracking) {
            /* 平稳握持/平放超过 300ms 时刷新当前正姿重力锚点 */
            if (!s_facedown_armed && grav_valid && quiet_ms >= 300LL) {
                if (!s_anchor_valid) {
                    s_anchor_ux = ux;
                    s_anchor_uy = uy;
                    s_anchor_uz = uz;
                    s_anchor_valid = true;
                } else {
                    float a = dt * 2.5f;
                    s_anchor_ux += (ux - s_anchor_ux) * a;
                    s_anchor_uy += (uy - s_anchor_uy) * a;
                    s_anchor_uz += (uz - s_anchor_uz) * a;
                    float an = sqrtf(s_anchor_ux * s_anchor_ux + s_anchor_uy * s_anchor_uy +
                                     s_anchor_uz * s_anchor_uz);
                    if (an > 0.2f) {
                        s_anchor_ux /= an;
                        s_anchor_uy /= an;
                        s_anchor_uz /= an;
                    }
                }
            }
            /* 开始明显旋转（>=30dps）时冻结锚点并进入三轴净旋转向量积分追踪 */
            if (s_anchor_valid && !s_facedown_armed && gyr_mag >= 30.0f) {
                s_rot_tracking = true;
                s_rot_start_ms = now_ms;
                s_rot_x_deg = gx * dt;
                s_rot_y_deg = gy * dt;
                s_rot_z_deg = gz * dt;
            }
        } else {
            /* 向量净积分：来回晃手正负抵消接近 0°，只有单向持续翻转才会累积到 180°/360° */
            s_rot_x_deg += gx * dt;
            s_rot_y_deg += gy * dt;
            s_rot_z_deg += gz * dt;

            float rot_xy_deg = hypotf(s_rot_x_deg, s_rot_y_deg);
            float abs_rot_z = fabsf(s_rot_z_deg);

            /* 通道一：正面朝上 -> 绕横/纵轴翻扣 180° 朝下（武装等待翻回正面完成 360°） */
            if (grav_valid && s_anchor_uz > 0.25f && uz < -0.55f && rot_xy_deg >= 115.0f) {
                s_facedown_armed = true;
                s_facedown_armed_ms = now_ms;
                reset_tracking_state(now_ms, false);
                ESP_LOGI(TAG, "检测到 180° 翻扣朝下 (rot_xy=%.0f°, uz=%.2f)，等待翻回正面完成 360°",
                         rot_xy_deg, uz);
            }
            /* 通道二：竖拿/斜拿状态下在屏幕平面内上下倒转 180°（重力面内掉头 + 绕法线净转 >=120°） */
            else if (cooldown_ok && grav_valid && uz > -0.45f && abs_rot_z >= 120.0f) {
                float p0 = hypotf(s_anchor_ux, s_anchor_uy);
                float p1 = hypotf(ux, uy);
                if (p0 >= 0.30f && p1 >= 0.30f) {
                    float cos2d = (s_anchor_ux * ux + s_anchor_uy * uy) / (p0 * p1);
                    if (cos2d <= -0.75f) {
                        flip_triggered = true;
                        trigger_kind = "invert180_plane";
                        reset_tracking_state(now_ms, true);
                    }
                }
            }
            /* 通道三：完全平放桌面时绕屏幕法线顺/逆时针水平转满一整圈 360°（>=310°） */
            if (!flip_triggered && s_rot_tracking && cooldown_ok && grav_valid &&
                s_anchor_uz > 0.80f && uz > 0.75f && abs_rot_z >= 310.0f) {
                flip_triggered = true;
                trigger_kind = "spin360_flat";
                reset_tracking_state(now_ms, true);
            }

            /* 追踪超时（>3.2s）或中途停稳超过 450ms 未达 180°/360°：自动放弃并重新锚定当前姿态 */
            if (!flip_triggered && s_rot_tracking &&
                ((now_ms - s_rot_start_ms) > 3200LL || quiet_ms >= 450LL)) {
                reset_tracking_state(now_ms, true);
            }
        }
    }

    /* 2C. 高阈值短促拍击或快速来回晃动惊觉（与 180°/360° 翻转严格隔离，平时轻拿斜拿零误触） */
    if (!flip_triggered && !s_facedown_armed && s_gravity_inited &&
        (now_ms - s_last_flip_ms) >= 2800LL &&
        (now_ms - s_last_startle_ms) >= 4500LL) {
        if (dyn_g >= 0.72f) {
            startle_triggered = true;
            trigger_kind = "shake_jolt";
        } else if (gyr_mag >= 165.0f) {
            float dom = (fabsf(gx) >= fabsf(gy) && fabsf(gx) >= fabsf(gz))
                            ? gx
                            : ((fabsf(gy) >= fabsf(gz)) ? gy : gz);
            int8_t cur_sign = (dom >= 0.0f) ? 1 : -1;
            if (s_shake_peak_sign != 0 && cur_sign != s_shake_peak_sign &&
                (now_ms - s_shake_peak_ms) <= 360LL) {
                startle_triggered = true;
                trigger_kind = "shake_wiggle";
                s_shake_peak_sign = 0;
            } else {
                s_shake_peak_sign = cur_sign;
                s_shake_peak_ms = now_ms;
            }
        } else if (s_shake_peak_sign != 0 && (now_ms - s_shake_peak_ms) > 400LL) {
            s_shake_peak_sign = 0;
        }
    }

    float snap_rot_xy = hypotf(s_rot_x_deg, s_rot_y_deg);
    float snap_rot_z = s_rot_z_deg;
    bool snap_armed = s_facedown_armed;

    portENTER_CRITICAL(&s_imu_mux);
    s_ax_g = ax;
    s_ay_g = ay;
    s_az_g = az;
    s_gx_dps = gx;
    s_gy_dps = gy;
    s_gz_dps = gz;
    if (flip_triggered) {
        s_last_flip_ms = now_ms;
        s_flip_count++;
        s_last_trigger_kind = trigger_kind ? trigger_kind : "flip";
    } else if (startle_triggered) {
        s_last_startle_ms = now_ms;
        s_startle_count++;
        s_last_trigger_kind = trigger_kind ? trigger_kind : "shake";
    }
    portEXIT_CRITICAL(&s_imu_mux);

    (void)snap_rot_xy;
    (void)snap_rot_z;
    (void)snap_armed;

    if (flip_triggered) {
        ESP_LOGI(TAG, "检测到 %s 180°/360° 翻转动作 (u=(%.2f,%.2f,%.2f))，触发专属 60FPS 动效",
                 trigger_kind ? trigger_kind : "flip", ux, uy, uz);
        botbod_app_poke_activity();
        botbod_ui_menu_on_imu_flip();
        botbod_avatar_trigger_flip_fx();
    } else if (startle_triggered) {
        ESP_LOGI(TAG, "检测到机身%s冲击/晃动 (dyn_g=%.2fg, gyr=%.0fdps)，触发惊觉回神",
                 trigger_kind ? trigger_kind : "shake", dyn_g, gyr_mag);
        botbod_app_poke_activity();
        (void)botbod_avatar_trigger_startle(1u);
    }
}

bool botbod_imu_get_state(botbod_imu_state_t *out) {
    if (!out) {
        return false;
    }
    int64_t now_ms = esp_timer_get_time() / 1000LL;
    portENTER_CRITICAL(&s_imu_mux);
    out->ready = s_imu_ready;
    out->ax_g = s_ax_g;
    out->ay_g = s_ay_g;
    out->az_g = s_az_g;
    out->gx_dps = s_gx_dps;
    out->gy_dps = s_gy_dps;
    out->gz_dps = s_gz_dps;
    out->rot_xy_deg = hypotf(s_rot_x_deg, s_rot_y_deg);
    out->rot_z_deg = s_rot_z_deg;
    out->facedown_armed = s_facedown_armed;
    int64_t still = now_ms - s_last_motion_ms;
    out->still_ms = (still > 0) ? (uint32_t)still : 0u;
    out->flip_count = s_flip_count;
    portEXIT_CRITICAL(&s_imu_mux);
    return out->ready;
}

bool botbod_imu_handle_serial_cmd(const char *line, char *reply_buf, size_t reply_cap) {
    if (!line || !reply_buf || reply_cap < 32u) {
        return false;
    }
    if (line[0] == '>') {
        line++;
    }
    if (strncmp(line, "imu", 3) != 0 || (line[3] != '\0' && line[3] != ' ')) {
        return false;
    }

    const char *arg = line + 3;
    while (*arg == ' ') arg++;

    if (strcmp(arg, "zero") == 0) {
        int64_t now_ms = esp_timer_get_time() / 1000LL;
        reset_tracking_state(now_ms, true);
        s_facedown_armed = false;
        s_gyro_bias_inited = false;
        snprintf(reply_buf, reply_cap, "@imu zero ok");
        return true;
    }
    if (strcmp(arg, "flip") == 0) {
        int64_t now_ms = esp_timer_get_time() / 1000LL;
        portENTER_CRITICAL(&s_imu_mux);
        s_last_flip_ms = now_ms;
        s_flip_count++;
        s_last_trigger_kind = "serial_flip";
        portEXIT_CRITICAL(&s_imu_mux);
        botbod_app_poke_activity();
        botbod_ui_menu_on_imu_flip();
        botbod_avatar_trigger_flip_fx();
        snprintf(reply_buf, reply_cap, "@imu flip ok count=%u", (unsigned)s_flip_count);
        return true;
    }
    if (strcmp(arg, "startle") == 0) {
        int64_t now_ms = esp_timer_get_time() / 1000LL;
        portENTER_CRITICAL(&s_imu_mux);
        s_last_startle_ms = now_ms;
        s_startle_count++;
        s_last_trigger_kind = "serial_startle";
        portEXIT_CRITICAL(&s_imu_mux);
        botbod_app_poke_activity();
        (void)botbod_avatar_trigger_startle(1u);
        snprintf(reply_buf, reply_cap, "@imu startle ok count=%u", (unsigned)s_startle_count);
        return true;
    }

    botbod_imu_state_t st;
    botbod_imu_get_state(&st);
    snprintf(reply_buf, reply_cap,
             "@imu {\"ready\":%s,\"addr\":\"0x%02X\",\"who\":\"0x%02X\",\"rev\":\"0x%02X\","
             "\"mode\":\"flip180_360_only\","
             "\"ax\":%.3f,\"ay\":%.3f,\"az\":%.3f,\"gx\":%.1f,\"gy\":%.1f,\"gz\":%.1f,"
             "\"rot_xy\":%.1f,\"rot_z\":%.1f,\"armed\":%s,\"still_ms\":%u,\"flips\":%u,"
             "\"last\":\"%s\",\"errs\":%u}",
             st.ready ? "true" : "false", s_imu_addr, s_imu_who, s_imu_rev,
             st.ax_g, st.ay_g, st.az_g, st.gx_dps, st.gy_dps, st.gz_dps,
             st.rot_xy_deg, st.rot_z_deg, st.facedown_armed ? "true" : "false",
             (unsigned)st.still_ms, (unsigned)st.flip_count,
             s_last_trigger_kind, (unsigned)s_read_errors);
    return true;
}
