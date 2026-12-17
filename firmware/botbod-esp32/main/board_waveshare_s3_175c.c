/*
 * Copyright (c) BotBod Contributors
 * 微雪 Waveshare ESP32-S3-Touch-AMOLED-1.75C 纯自主板级硬件适配层
 * 基于公开开源 BSP waveshare/esp32_s3_touch_amoled_1_75c（零第三方私有固件依赖）
 * SPDX-License-Identifier: Apache-2.0
 */

#include "board_hal.h"
#include "botbod_app_shared.h"
#include "botbod_core.h"
#include "botbod_disp.h"

#include <math.h>
#include <stdatomic.h>
#include <stdio.h>

#include "bsp/display.h"
#include "bsp/esp-bsp.h"
#include "driver/gpio.h"
#include "driver/i2s_std.h"
#include "driver/spi_master.h"
#include "esp_check.h"
#include "esp_codec_dev.h"
#include "esp_heap_caps.h"
#include "esp_lcd_co5300.h"
#include "esp_lcd_panel_io.h"
#include "esp_lcd_panel_ops.h"
#include "esp_log.h"
#include "esp_system.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/semphr.h"
#include "freertos/task.h"

static const char *TAG = "botbod.board.175c";
static esp_lcd_panel_handle_t s_panel = NULL;
static esp_lcd_panel_io_handle_t s_panel_io = NULL;

/* 微雪 1.75C 原理图 LCD_TE 连接至 GPIO13；支持 40 MHz 默认安全频率与 80 MHz 试运行频率 */
#define BOTBOD_175C_LCD_TE_GPIO     GPIO_NUM_13
#define BOTBOD_175C_LCD_PCLK_40MHZ  (40 * 1000 * 1000)
#define BOTBOD_175C_LCD_PCLK_80MHZ  (80 * 1000 * 1000)

/* 与微雪官方 1.75C BSP 严格一致的 CO5300 初始化序列（含 0x35 0x00 开启 TE 输出） */
static const co5300_lcd_init_cmd_t k_co5300_init_cmds[] = {
    {0xFE, (uint8_t[]){0x20}, 1, 0},
    {0x19, (uint8_t[]){0x10}, 1, 0},
    {0x1C, (uint8_t[]){0xA0}, 1, 0},

    {0xFE, (uint8_t[]){0x00}, 1, 0},
    {0xC4, (uint8_t[]){0x80}, 1, 0},
    {0x3A, (uint8_t[]){0x55}, 1, 0},
    {0x35, (uint8_t[]){0x00}, 1, 0},
    {0x53, (uint8_t[]){0x20}, 1, 0},
    {0x51, (uint8_t[]){0xFF}, 1, 0},
    {0x63, (uint8_t[]){0xFF}, 1, 0},
    {0x2A, (uint8_t[]){0x00, 0x06, 0x01, 0xD7}, 4, 0},
    {0x2B, (uint8_t[]){0x00, 0x00, 0x01, 0xD1}, 4, 600},
    {0x11, NULL, 0, 600},
    {0x29, NULL, 0, 0},
};

extern esp_err_t bsp_touch_new(const bsp_display_cfg_t *cfg, esp_lcd_touch_handle_t *ret_touch);

/* 开机 40 ms 轻量化电平采样自检：确认 GPIO13 存在真实 60 Hz TE 脉冲（不提前抢装 GPIO ISR 服务） */
static bool detect_lcd_te_signal(gpio_num_t te_gpio) {
    const gpio_config_t cfg = {
        .pin_bit_mask = 1ULL << te_gpio,
        .mode = GPIO_MODE_INPUT,
        .pull_up_en = GPIO_PULLUP_ENABLE,
        .pull_down_en = GPIO_PULLDOWN_DISABLE,
        .intr_type = GPIO_INTR_DISABLE,
    };
    if (gpio_config(&cfg) != ESP_OK) {
        return false;
    }

    int last = gpio_get_level(te_gpio);
    uint32_t edges = 0;
    for (int slice = 0; slice < 10; ++slice) {
        int64_t t_end = esp_timer_get_time() + 4000LL;
        while (esp_timer_get_time() < t_end) {
            int cur = gpio_get_level(te_gpio);
            if (cur != last) {
                edges++;
                last = cur;
            }
            esp_rom_delay_us(50);
        }
        vTaskDelay(1);
    }
    ESP_LOGI(TAG, "CO5300 TE 引脚 GPIO%d 40ms 边沿检测计数=%u", (int)te_gpio, (unsigned)edges);
    return edges >= 2u;
}

static esp_err_t send_co5300_cmd(uint8_t cmd) {
    if (!s_panel_io) {
        return ESP_ERR_INVALID_STATE;
    }
    uint32_t lcd_cmd = ((uint32_t)0x02 << 24) | ((uint32_t)cmd << 8);
    return esp_lcd_panel_io_tx_param(s_panel_io, (int)lcd_cmd, NULL, 0);
}

static esp_err_t send_co5300_brightness(int percent) {
    if (!s_panel_io) {
        return ESP_ERR_INVALID_STATE;
    }
    if (percent < 0) percent = 0;
    if (percent > 100) percent = 100;
    uint8_t raw = (uint8_t)(percent * 255 / 100);
    uint32_t lcd_cmd = ((uint32_t)0x02 << 24) | ((uint32_t)0x51 << 8);
    return esp_lcd_panel_io_tx_param(s_panel_io, (int)lcd_cmd, &raw, 1);
}

/* CO5300 AMOLED 466x466 面板 QSPI 驱动初始化（支持 40 MHz 常规与 80 MHz 试运行频率） */
static esp_err_t init_co5300_qspi_panel(uint32_t pclk_hz,
                                        esp_lcd_panel_handle_t *ret_panel,
                                        esp_lcd_panel_io_handle_t *ret_io) {
    /*
     * 配合 botbod_disp.c 的 466x32x2 = 29,824 B 内部 DMA 双条带缓冲：
     * - max_transfer_sz = 32 KB >= 29,824 B，单条带零拷贝一次 DMA 事务直发，不再经过 PSRAM 转发分片；
     * - 彻底消除旧管线每次发送 PSRAM 触发的 2x16 KB 动态内部拷贝开销。
     */
    const size_t max_transfer_bytes = 32u * 1024u;

    const spi_bus_config_t buscfg = CO5300_PANEL_BUS_QSPI_CONFIG(BSP_LCD_PCLK,
                                                                 BSP_LCD_DATA0,
                                                                 BSP_LCD_DATA1,
                                                                 BSP_LCD_DATA2,
                                                                 BSP_LCD_DATA3,
                                                                 max_transfer_bytes);
    bool bus_inited = false;
    esp_lcd_panel_io_handle_t io = NULL;
    esp_lcd_panel_handle_t panel = NULL;
    esp_err_t ret = spi_bus_initialize(BSP_LCD_SPI_NUM, &buscfg, SPI_DMA_CH_AUTO);
    if (ret != ESP_OK) {
        ESP_LOGE(TAG, "初始化 CO5300 QSPI 总线失败 (%s)", esp_err_to_name(ret));
        return ret;
    }
    bus_inited = true;

    esp_lcd_panel_io_spi_config_t io_config = CO5300_PANEL_IO_QSPI_CONFIG(BSP_LCD_CS, NULL, NULL);
    io_config.pclk_hz = pclk_hz;
    io_config.trans_queue_depth = 2;
    io_config.flags.psram_dma_direct = 0;

    ret = esp_lcd_new_panel_io_spi((esp_lcd_spi_bus_handle_t)BSP_LCD_SPI_NUM, &io_config, &io);
    if (ret != ESP_OK) {
        ESP_LOGE(TAG, "创建 CO5300 QSPI 面板通道失败 (%s)", esp_err_to_name(ret));
        goto err_cleanup;
    }

    co5300_vendor_config_t vendor_config = {
        .init_cmds = k_co5300_init_cmds,
        .init_cmds_size = sizeof(k_co5300_init_cmds) / sizeof(k_co5300_init_cmds[0]),
        .flags = {
            .use_qspi_interface = 1,
        },
    };
    const esp_lcd_panel_dev_config_t panel_config = {
        .reset_gpio_num = BSP_LCD_RST,
        .rgb_ele_order = LCD_RGB_ELEMENT_ORDER_RGB,
        .bits_per_pixel = BSP_LCD_BITS_PER_PIXEL,
        .vendor_config = &vendor_config,
    };
    ret = esp_lcd_new_panel_co5300(io, &panel_config, &panel);
    if (ret != ESP_OK) {
        ESP_LOGE(TAG, "创建 CO5300 面板驱动失败 (%s)", esp_err_to_name(ret));
        goto err_cleanup;
    }
    if ((ret = esp_lcd_panel_set_gap(panel, 0x06, 0)) != ESP_OK ||
        (ret = esp_lcd_panel_reset(panel)) != ESP_OK ||
        (ret = esp_lcd_panel_init(panel)) != ESP_OK ||
        (ret = esp_lcd_panel_disp_on_off(panel, true)) != ESP_OK) {
        ESP_LOGE(TAG, "配置或点亮 CO5300 面板失败 (%s)", esp_err_to_name(ret));
        goto err_cleanup;
    }

    *ret_panel = panel;
    *ret_io = io;
    return ESP_OK;

err_cleanup:
    if (panel) {
        esp_lcd_panel_del(panel);
    }
    if (io) {
        esp_lcd_panel_io_del(io);
    }
    if (bus_inited) {
        spi_bus_free(BSP_LCD_SPI_NUM);
    }
    return ret;
}

static lv_display_t *start_display_stripe_pipeline(void) {
    /*
     * 40 MHz 安全出厂默认与 80 MHz 15 秒安全试运行保护状态机：
     * 1. 若检测到试运行标记 bb_qspi_trial == 1：先将 NVS 频率强制写回 40 并清除标记，
     *    再以 80 MHz 初始化面板并置 trial_active=true（超时/花屏/死机重启 100% 自动回 40）；
     * 2. 仅当 NVS 已显式持久化确认 bb_qspi_mhz == 80（且非异常复位）时才直接以 80 MHz 启动；
     *    全新空 NVS 板卡默认安全走 40 MHz，需经 15 秒 80 MHz 试运行确认后方落盘 80；
     * 3. 以 80 MHz 启动前检查上次复位原因，如属异常宕机/看门狗/欠压则自动回退并落盘 40 MHz。
     */
    int saved_mhz = 40;
    int trial_flag = 0;
    bool has_saved_mhz = botbod_net_nvs_get_int("bb_qspi_mhz", 40, &saved_mhz);
    botbod_net_nvs_get_int("bb_qspi_trial", 0, &trial_flag);
    esp_reset_reason_t boot_rr = esp_reset_reason();
    ESP_LOGI(TAG, "显示总线冷启判定: reset_reason=%d, has_nvs_mhz=%d, nvs_mhz=%d, nvs_trial=%d",
             (int)boot_rr, has_saved_mhz ? 1 : 0, saved_mhz, trial_flag);

    uint32_t pclk_hz = BOTBOD_175C_LCD_PCLK_40MHZ;
    bool qspi_trial_active = false;
    if (trial_flag != 0) {
        botbod_net_nvs_set_int("bb_qspi_mhz", 40);
        botbod_net_nvs_set_int("bb_qspi_trial", 0);
        pclk_hz = BOTBOD_175C_LCD_PCLK_80MHZ;
        qspi_trial_active = true;
        ESP_LOGW(TAG, "进入 80 MHz QSPI 试运行模式：已预先将 NVS 回退值写为 40 MHz，需 15 秒内确认保留");
    } else if (has_saved_mhz && saved_mhz >= 80) {
        if (boot_rr == ESP_RST_PANIC || boot_rr == ESP_RST_INT_WDT ||
            boot_rr == ESP_RST_TASK_WDT || boot_rr == ESP_RST_BROWNOUT) {
            botbod_net_nvs_set_int("bb_qspi_mhz", 40);
            pclk_hz = BOTBOD_175C_LCD_PCLK_40MHZ;
            ESP_LOGW(TAG, "检测到异常复位 (reason=%d)，已自动将 QSPI 从 80 MHz 回退至 40 MHz", (int)boot_rr);
        } else {
            pclk_hz = BOTBOD_175C_LCD_PCLK_80MHZ;
            ESP_LOGI(TAG, "以已确认保留的 80 MHz QSPI 频率启动 CO5300 面板");
        }
    } else {
        pclk_hz = BOTBOD_175C_LCD_PCLK_40MHZ;
        ESP_LOGI(TAG, "以安全默认 40 MHz 标准频率启动 CO5300 面板");
    }

    esp_lcd_panel_handle_t panel = NULL;
    esp_lcd_panel_io_handle_t io = NULL;
    if (init_co5300_qspi_panel(pclk_hz, &panel, &io) != ESP_OK || !panel || !io) {
        if (pclk_hz != BOTBOD_175C_LCD_PCLK_40MHZ) {
            ESP_LOGE(TAG, "80 MHz 初始化面板失败，降级回退至 40 MHz");
            botbod_net_nvs_set_int("bb_qspi_mhz", 40);
            botbod_net_nvs_set_int("bb_qspi_trial", 0);
            pclk_hz = BOTBOD_175C_LCD_PCLK_40MHZ;
            qspi_trial_active = false;
            if (init_co5300_qspi_panel(pclk_hz, &panel, &io) != ESP_OK || !panel || !io) {
                return NULL;
            }
        } else {
            return NULL;
        }
    }
    s_panel = panel;
    s_panel_io = io;

    /* 等待 CO5300 稳定输出 60 Hz 扫描信号后再采样 GPIO13 TE 脉冲 */
    vTaskDelay(pdMS_TO_TICKS(25));
    bool te_available = detect_lcd_te_signal(BOTBOD_175C_LCD_TE_GPIO);

    bsp_display_cfg_t touch_bsp_cfg = {
        .rotation = ESP_LV_ADAPTER_ROTATE_0,
        .tear_avoid_mode = ESP_LV_ADAPTER_TEAR_AVOID_MODE_NONE,
        .touch_flags = {
            .swap_xy = 0,
            .mirror_x = 1,
            .mirror_y = 1,
        },
    };
    esp_lcd_touch_handle_t tp = NULL;
    if (bsp_touch_new(&touch_bsp_cfg, &tp) != ESP_OK || !tp) {
        ESP_LOGW(TAG, "CST9217 电容触摸初始化降级，继续启动显示子系统");
        tp = NULL;
    }

    /* 在启动 bb_lvgl 渲染任务前设置初始面板亮度，避免与任务并发无锁写 QSPI */
    send_co5300_brightness(100);

    const botbod_disp_config_t disp_cfg = {
        .panel = panel,
        .panel_io = io,
        .touch = tp,
        .te_gpio = BOTBOD_175C_LCD_TE_GPIO,
        .hor_res = BSP_LCD_H_RES,
        .ver_res = BSP_LCD_V_RES,
        .qspi_hz = pclk_hz,
        .te_available = te_available,
        .qspi_trial_active = qspi_trial_active,
    };
    if (botbod_disp_init(&disp_cfg) != ESP_OK) {
        return NULL;
    }

    return botbod_disp_get_display();
}

/* 微雪 1.75C 物理按键：上方 PWR 经反相器接 GPIO3（高有效）；下方 BOOT 接 GPIO0（低有效） */
#define BOTBOD_175C_PWR_GPIO GPIO_NUM_3
#define BOTBOD_175C_BOOT_GPIO GPIO_NUM_0

static const botbod_board_info_t k_board_info = {
    .board_id = "botbod-waveshare-s3-175c",
    .model_name = "Waveshare ESP32-S3-Touch-AMOLED-1.75C",
    .screen_w = BSP_LCD_H_RES,
    .screen_h = BSP_LCD_V_RES,
    .round_screen = true,
    .has_touch = true,
    .has_audio = true,
};

static lv_display_t *s_disp = NULL;
static esp_codec_dev_handle_t s_spk_dev = NULL;
static esp_codec_dev_handle_t s_mic_dev = NULL;
static StaticSemaphore_t s_audio_mutex_buf;
static SemaphoreHandle_t s_audio_mutex = NULL;
static StaticSemaphore_t s_mic_mutex_buf;
static SemaphoreHandle_t s_mic_mutex = NULL;
static atomic_bool s_spk_opened = ATOMIC_VAR_INIT(false);
static atomic_bool s_mic_opened = ATOMIC_VAR_INIT(false);
static atomic_int s_brightness_pct = ATOMIC_VAR_INIT(80);
static atomic_bool s_display_asleep = ATOMIC_VAR_INIT(false);
static atomic_int s_volume_pct = ATOMIC_VAR_INIT(75);
static atomic_bool s_speaker_enabled = ATOMIC_VAR_INIT(true);
static atomic_int s_mic_gain_db = ATOMIC_VAR_INIT(24);
static atomic_bool s_mic_muted = ATOMIC_VAR_INIT(false);
static atomic_int s_audio_level_milli = ATOMIC_VAR_INIT(0);
static atomic_int_fast64_t s_audio_level_ts_ms = ATOMIC_VAR_INIT(0);
static atomic_int_fast64_t s_last_spk_write_ms = ATOMIC_VAR_INIT(-100000);
static bool s_prev_talk = false;
static bool s_prev_aux = false;
static atomic_bool s_isr_talk_press = ATOMIC_VAR_INIT(false);
static atomic_bool s_isr_aux_press = ATOMIC_VAR_INIT(false);
static atomic_int_fast64_t s_isr_talk_last_us = ATOMIC_VAR_INIT(0);
static atomic_int_fast64_t s_isr_aux_last_us = ATOMIC_VAR_INIT(0);

static void IRAM_ATTR pwr_btn_isr_handler(void *arg) {
    (void)arg;
    int64_t now_us = esp_timer_get_time();
    int64_t prev_us = atomic_load_explicit(&s_isr_talk_last_us, memory_order_relaxed);
    if ((now_us - prev_us) >= 60000LL) {
        atomic_store_explicit(&s_isr_talk_last_us, now_us, memory_order_relaxed);
        atomic_store_explicit(&s_isr_talk_press, true, memory_order_release);
    }
}

static void IRAM_ATTR boot_btn_isr_handler(void *arg) {
    (void)arg;
    int64_t now_us = esp_timer_get_time();
    int64_t prev_us = atomic_load_explicit(&s_isr_aux_last_us, memory_order_relaxed);
    if ((now_us - prev_us) >= 60000LL) {
        atomic_store_explicit(&s_isr_aux_last_us, now_us, memory_order_relaxed);
        atomic_store_explicit(&s_isr_aux_press, true, memory_order_release);
    }
}

static void init_button_edge_interrupts(void) {
    esp_err_t isr_err = gpio_install_isr_service(ESP_INTR_FLAG_LOWMED);
    if (isr_err != ESP_OK && isr_err != ESP_ERR_INVALID_STATE) {
        ESP_LOGW(TAG, "安装按键 GPIO 中断服务降级 (%s)，回退电平轮询", esp_err_to_name(isr_err));
        return;
    }
    /* 上方 PWR 键经外部反相器按下为高电平（上升沿），下方 BOOT 键按下为低电平（下降沿） */
    (void)gpio_set_intr_type(BOTBOD_175C_PWR_GPIO, GPIO_INTR_POSEDGE);
    (void)gpio_set_intr_type(BOTBOD_175C_BOOT_GPIO, GPIO_INTR_NEGEDGE);
    esp_err_t e1 = gpio_isr_handler_add(BOTBOD_175C_PWR_GPIO, pwr_btn_isr_handler, NULL);
    esp_err_t e2 = gpio_isr_handler_add(BOTBOD_175C_BOOT_GPIO, boot_btn_isr_handler, NULL);
    if (e1 == ESP_OK && e2 == ESP_OK) {
        ESP_LOGI(TAG, "微雪 1.75C 双实体按键已启用硬件边沿中断锁存 (PWR=GPIO%d 上升沿, BOOT=GPIO%d 下降沿)",
                 (int)BOTBOD_175C_PWR_GPIO, (int)BOTBOD_175C_BOOT_GPIO);
    } else {
        ESP_LOGW(TAG, "实体按键中断挂接部分降级 (pwr=%s, boot=%s)，已由轮询兜底",
                 esp_err_to_name(e1), esp_err_to_name(e2));
    }
}

static void update_audio_level(const int16_t *pcm, size_t samples) {
    if (!pcm || samples == 0) {
        return;
    }
    uint64_t sum_abs = 0;
    for (size_t i = 0; i < samples; ++i) {
        int32_t v = (int32_t)pcm[i];
        sum_abs += (uint64_t)(v < 0 ? -v : v);
    }
    float avg = (float)sum_abs / (float)samples / 6000.0f;
    if (avg > 1.0f) {
        avg = 1.0f;
    }
    atomic_store(&s_audio_level_milli, (int)(avg * 1000.0f));
    atomic_store(&s_audio_level_ts_ms, esp_timer_get_time() / 1000LL);
}

const botbod_board_info_t *botbod_board_info(void) {
    return &k_board_info;
}

esp_err_t botbod_board_init(void) {
    ESP_RETURN_ON_ERROR(bsp_i2c_init(), TAG, "I2C 初始化失败");
    (void)botbod_imu_init();

    /* 初始化双实体按键 GPIO */
    gpio_config_t btn_cfg = {
        .pin_bit_mask = (1ULL << BOTBOD_175C_BOOT_GPIO) | (1ULL << BOTBOD_175C_PWR_GPIO),
        .mode = GPIO_MODE_INPUT,
        .pull_up_en = GPIO_PULLUP_ENABLE,
        .pull_down_en = GPIO_PULLDOWN_DISABLE,
        .intr_type = GPIO_INTR_DISABLE,
    };
    gpio_config(&btn_cfg);
    /* GPIO3 外部接反相器，关闭内部上拉避免电平牵拉 */
    gpio_set_pull_mode(BOTBOD_175C_PWR_GPIO, GPIO_FLOATING);

    s_prev_talk = (gpio_get_level(BOTBOD_175C_PWR_GPIO) == 1);
    s_prev_aux = (gpio_get_level(BOTBOD_175C_BOOT_GPIO) == 0);

    /* 启动 466x466 AMOLED 自主条带直出显示管线（2x30KB 内部DMA零拷贝 + 双沿TE锁相）与 CST9217 触摸 */
    s_disp = start_display_stripe_pipeline();
    if (!s_disp) {
        ESP_LOGE(TAG, "微雪 1.75C 显示子系统启动失败");
        return ESP_FAIL;
    }
    /* 在 TE 探测与显示管线初始化完成后启用双物理按键硬件中断锁存，避免录音采音期间短按漏边沿 */
    init_button_edge_interrupts();
    botbod_board_set_brightness(atomic_load(&s_brightness_pct));

    /* 显式按 16 kHz 单声道全双工初始化 I2S（避免微雪 BSP 默认 22050 Hz 造成 16 kHz 语音变调） */
    const i2s_std_config_t i2s_16k_cfg = {
        .clk_cfg = I2S_STD_CLK_DEFAULT_CONFIG(16000),
        .slot_cfg = I2S_STD_PHILIP_SLOT_DEFAULT_CONFIG(I2S_DATA_BIT_WIDTH_16BIT, I2S_SLOT_MODE_MONO),
        .gpio_cfg = {
            .mclk = BSP_I2S_MCLK,
            .bclk = BSP_I2S_SCLK,
            .ws = BSP_I2S_LCLK,
            .dout = BSP_I2S_DOUT,
            .din = BSP_I2S_DSIN,
            .invert_flags = {
                .mclk_inv = false,
                .bclk_inv = false,
                .ws_inv = false,
            },
        },
    };
    esp_err_t i2s_err = bsp_audio_init(&i2s_16k_cfg);
    if (i2s_err != ESP_OK) {
        ESP_LOGW(TAG, "显式 16 kHz I2S 初始化降级 (%s)，由编解码器按默认路径兜底",
                 esp_err_to_name(i2s_err));
    }

    /* 初始化音频编解码器（扬声器 + 麦克风），若硬件缺失降级继续运行 */
    if (!s_audio_mutex) {
        s_audio_mutex = xSemaphoreCreateMutexStatic(&s_audio_mutex_buf);
    }
    if (!s_mic_mutex) {
        s_mic_mutex = xSemaphoreCreateMutexStatic(&s_mic_mutex_buf);
    }
    s_spk_dev = bsp_audio_codec_speaker_init();
    s_mic_dev = bsp_audio_codec_microphone_init();

    ESP_LOGI(TAG,
             "微雪 1.75C 硬件初始化完成 (%ux%u AMOLED 内部DMA双条带直出, audio=%s, "
             "dma_free=%u, psram_free=%u)",
             k_board_info.screen_w, k_board_info.screen_h,
             (s_spk_dev && s_mic_dev) ? "ready" : "degraded",
             (unsigned)heap_caps_get_free_size(MALLOC_CAP_INTERNAL | MALLOC_CAP_DMA),
             (unsigned)heap_caps_get_free_size(MALLOC_CAP_SPIRAM));
    return ESP_OK;
}

lv_display_t *botbod_board_display(void) {
    return s_disp;
}

bool botbod_board_display_lock(uint32_t timeout_ms) {
    return botbod_disp_lock(timeout_ms);
}

void botbod_board_display_unlock(void) {
    botbod_disp_unlock();
}

esp_err_t botbod_board_set_brightness(int percent) {
    if (percent < 10) percent = 10;
    if (percent > 100) percent = 100;
    atomic_store(&s_brightness_pct, percent);
    if (atomic_load(&s_display_asleep)) {
        return ESP_OK;
    }
    if (!botbod_board_display_lock(500)) {
        ESP_LOGW(TAG, "调整屏幕亮度获取显示锁超时，跳过本次并发 SPI 写入");
        return ESP_ERR_TIMEOUT;
    }
    /* 拿锁后二次确认未并发进入休眠，杜绝向 Sleep In 面板写入非零亮度 */
    esp_err_t err = atomic_load(&s_display_asleep) ? ESP_OK : send_co5300_brightness(percent);
    botbod_board_display_unlock();
    return err;
}

int botbod_board_get_brightness(void) {
    return atomic_load(&s_brightness_pct);
}

esp_err_t botbod_board_set_display_sleep(bool asleep) {
    if (atomic_load(&s_display_asleep) == asleep) {
        return ESP_OK;
    }
    if (!botbod_board_display_lock(1000)) {
        ESP_LOGW(TAG, "切换显示休眠获取显示锁超时，绝不无锁写 SPI");
        return ESP_ERR_TIMEOUT;
    }
    /* 在显示锁内完成最终幂等判定与状态切换，彻底杜绝休眠/唤醒并发竞态反转导致死黑屏 */
    if (atomic_load(&s_display_asleep) == asleep) {
        botbod_board_display_unlock();
        return ESP_OK;
    }
    /* 等待在飞 QSPI DMA 彻底完成，防止与控制命令争用总线 */
    botbod_disp_wait_dma_idle();

    esp_err_t err = ESP_OK;
    if (asleep) {
        /* 先立休眠标志并停 TE/刷新，避免休眠发命令期间 Core 0 与 LVGL 继续产生新帧 */
        atomic_store(&s_display_asleep, true);
        botbod_disp_set_sleep(true);
        botbod_imu_set_sleep(true);
        (void)send_co5300_brightness(0);
        esp_err_t e1 = send_co5300_cmd(0x28);
        vTaskDelay(pdMS_TO_TICKS(20));
        esp_err_t e2 = send_co5300_cmd(0x10);
        vTaskDelay(pdMS_TO_TICKS(5));
        err = (e1 != ESP_OK) ? e1 : e2;
        ESP_LOGI(TAG, "CO5300 已进入低功耗熄屏休眠 (0x28 + 0x10, TE 中断已暂停)");
    } else {
        /* 硬件完全点亮并恢复亮度后再清除休眠标志，避免 120ms 稳定等待期间 Core 0 提前空转 */
        int target_pct = atomic_load(&s_brightness_pct);
        esp_err_t e1 = send_co5300_cmd(0x11);
        vTaskDelay(pdMS_TO_TICKS(120));
        esp_err_t e2 = send_co5300_cmd(0x29);
        vTaskDelay(pdMS_TO_TICKS(20));
        esp_err_t e3 = send_co5300_brightness(target_pct);
        atomic_store(&s_display_asleep, false);
        botbod_disp_set_sleep(false);
        botbod_imu_set_sleep(false);
        err = (e1 != ESP_OK) ? e1 : ((e2 != ESP_OK) ? e2 : e3);
        ESP_LOGI(TAG, "CO5300 已从低功耗休眠唤醒 (0x11 + 0x29, brightness=%d%%, TE 中断已恢复)", target_pct);
    }
    botbod_board_display_unlock();
    return err;
}

bool botbod_board_is_display_asleep(void) {
    return atomic_load(&s_display_asleep);
}

uint32_t botbod_board_poll_buttons(void) {
    uint32_t events = 0u;
    bool latched_talk = atomic_exchange_explicit(&s_isr_talk_press, false, memory_order_acq_rel);
    bool latched_aux = atomic_exchange_explicit(&s_isr_aux_press, false, memory_order_acq_rel);
    bool talk_now = (gpio_get_level(BOTBOD_175C_PWR_GPIO) == 1);
    bool aux_now = (gpio_get_level(BOTBOD_175C_BOOT_GPIO) == 0);

    if (talk_now && !s_prev_talk) {
        events |= BOTBOD_BTN_TALK_PRESS;
    } else if (latched_talk && !s_prev_talk) {
        /* 两次轮询间隙完成的快速短按由硬件中断锁存无损补发，彻底消除录音期间漏按 */
        events |= BOTBOD_BTN_TALK_PRESS | BOTBOD_BTN_TALK_RELEASE;
    }
    if (!talk_now && s_prev_talk) {
        events |= BOTBOD_BTN_TALK_RELEASE;
    }

    if (aux_now && !s_prev_aux) {
        events |= BOTBOD_BTN_AUX_PRESS;
    } else if (latched_aux && !s_prev_aux) {
        events |= BOTBOD_BTN_AUX_PRESS | BOTBOD_BTN_AUX_RELEASE;
    }
    if (!aux_now && s_prev_aux) {
        events |= BOTBOD_BTN_AUX_RELEASE;
    }

    s_prev_talk = talk_now;
    s_prev_aux = aux_now;
    return events;
}

static void audio_ctl_lock(void) {
    if (!s_audio_mutex) {
        s_audio_mutex = xSemaphoreCreateMutexStatic(&s_audio_mutex_buf);
    }
    if (s_audio_mutex) {
        xSemaphoreTake(s_audio_mutex, portMAX_DELAY);
    }
}

static void audio_ctl_unlock(void) {
    if (s_audio_mutex) {
        xSemaphoreGive(s_audio_mutex);
    }
}

static void mic_ctl_lock(void) {
    if (!s_mic_mutex) {
        s_mic_mutex = xSemaphoreCreateMutexStatic(&s_mic_mutex_buf);
    }
    if (s_mic_mutex) {
        xSemaphoreTake(s_mic_mutex, portMAX_DELAY);
    }
}

static void mic_ctl_unlock(void) {
    if (s_mic_mutex) {
        xSemaphoreGive(s_mic_mutex);
    }
}

esp_err_t botbod_board_audio_open(uint32_t sample_rate_hz) {
    esp_codec_dev_sample_info_t fs = {
        .bits_per_sample = 16,
        .channel = 1,
        .sample_rate = sample_rate_hz ? sample_rate_hz : 16000u,
    };
    esp_err_t res = ESP_OK;

    audio_ctl_lock();
    if (s_spk_dev && !atomic_load(&s_spk_opened)) {
        if (esp_codec_dev_open(s_spk_dev, &fs) == ESP_CODEC_DEV_OK) {
            atomic_store(&s_spk_opened, true);
            esp_codec_dev_set_out_vol(s_spk_dev, atomic_load(&s_volume_pct));
            esp_codec_dev_set_out_mute(s_spk_dev, !atomic_load(&s_speaker_enabled));
        } else {
            ESP_LOGW(TAG, "打开扬声器编解码器失败");
            res = ESP_FAIL;
        }
    }
    audio_ctl_unlock();

    mic_ctl_lock();
    if (s_mic_dev && !atomic_load(&s_mic_opened) && !atomic_load(&s_mic_muted)) {
        if (esp_codec_dev_open(s_mic_dev, &fs) == ESP_CODEC_DEV_OK) {
            atomic_store(&s_mic_opened, true);
            esp_codec_dev_set_in_gain(s_mic_dev, (float)atomic_load(&s_mic_gain_db));
        } else {
            ESP_LOGW(TAG, "打开麦克风编解码器失败");
            res = ESP_FAIL;
        }
    }
    mic_ctl_unlock();
    return res;
}

int botbod_board_audio_read(int16_t *pcm_out, size_t max_samples) {
    if (atomic_load(&s_mic_muted)) {
        return 0;
    }
    if (!s_mic_dev || !pcm_out || max_samples == 0) {
        return -1;
    }
    if (!atomic_load(&s_mic_opened)) {
        botbod_board_audio_open(16000u);
        if (!atomic_load(&s_mic_opened)) {
            return -1;
        }
    }
    int bytes = (int)(max_samples * sizeof(int16_t));
    int codec_ret = ESP_CODEC_DEV_WRONG_STATE;
    mic_ctl_lock();
    if (!atomic_load(&s_mic_muted) && s_mic_dev && atomic_load(&s_mic_opened)) {
        codec_ret = esp_codec_dev_read(s_mic_dev, pcm_out, bytes);
    } else {
        mic_ctl_unlock();
        return 0;
    }
    mic_ctl_unlock();
    if (atomic_load(&s_mic_muted)) {
        return 0;
    }
    if (codec_ret != ESP_CODEC_DEV_OK) {
        return -1;
    }
    update_audio_level(pcm_out, max_samples);
    return (int)max_samples;
}

int botbod_board_audio_probe_ambient(int16_t *pcm_out, size_t max_samples,
                                     float *out_rms, float *out_peak) {
    if (out_rms) *out_rms = 0.0f;
    if (out_peak) *out_peak = 0.0f;
    if (atomic_load(&s_mic_muted)) {
        return 0;
    }
    if (!s_mic_dev || !pcm_out || max_samples == 0) {
        return -1;
    }
    if (!atomic_load(&s_mic_opened)) {
        botbod_board_audio_open(16000u);
        if (!atomic_load(&s_mic_opened)) {
            return -1;
        }
    }
    int bytes = (int)(max_samples * sizeof(int16_t));
    int codec_ret = ESP_CODEC_DEV_WRONG_STATE;
    mic_ctl_lock();
    if (!atomic_load(&s_mic_muted) && s_mic_dev && atomic_load(&s_mic_opened)) {
        codec_ret = esp_codec_dev_read(s_mic_dev, pcm_out, bytes);
    } else {
        mic_ctl_unlock();
        return 0;
    }
    mic_ctl_unlock();
    if (atomic_load(&s_mic_muted)) {
        return 0;
    }
    if (codec_ret != ESP_CODEC_DEV_OK) {
        return -1;
    }
    /* 去直流偏置后计算窗口 RMS 与瞬时尖峰，不改写全局对口型音量 */
    int64_t sum = 0;
    for (size_t i = 0; i < max_samples; ++i) {
        sum += (int64_t)pcm_out[i];
    }
    int32_t dc = (int32_t)(sum / (int64_t)max_samples);
    double sum_sq = 0.0;
    int32_t peak_abs = 0;
    for (size_t i = 0; i < max_samples; ++i) {
        int32_t v = (int32_t)pcm_out[i] - dc;
        if (v < 0) v = -v;
        if (v > peak_abs) peak_abs = v;
        sum_sq += (double)v * (double)v;
    }
    float rms = (float)(sqrt(sum_sq / (double)max_samples) / 10000.0);
    float peak = (float)peak_abs / 22000.0f;
    if (rms > 1.0f) rms = 1.0f;
    if (peak > 1.0f) peak = 1.0f;
    if (out_rms) *out_rms = rms;
    if (out_peak) *out_peak = peak;
    return (int)max_samples;
}

int botbod_board_audio_write(const int16_t *pcm_in, size_t sample_count) {
    if (!s_spk_dev || !pcm_in || sample_count == 0) {
        return -1;
    }
    if (!atomic_load(&s_speaker_enabled)) {
        return (int)sample_count;
    }
    if (!atomic_load(&s_spk_opened)) {
        botbod_board_audio_open(16000u);
        if (!atomic_load(&s_spk_opened)) {
            return -1;
        }
    }
    update_audio_level(pcm_in, sample_count);
    /* 仅当写入包含非静音有效音频时刷新扬声器发声时间戳，避免静音冲刷帧拉长防回声尾窗 */
    bool has_audible = false;
    for (size_t i = 0u; i < sample_count; ++i) {
        if (pcm_in[i] != 0) {
            has_audible = true;
            break;
        }
    }
    if (has_audible) {
        atomic_store(&s_last_spk_write_ms, esp_timer_get_time() / 1000LL);
    }
    int bytes = (int)(sample_count * sizeof(int16_t));
    if (esp_codec_dev_write(s_spk_dev, (void *)pcm_in, bytes) != ESP_CODEC_DEV_OK) {
        return -1;
    }
    if (has_audible) {
        /* 写入完成后再刷新一次发声终点时刻，确保 280 ms 消散尾窗从最后一帧离开任务起算 */
        atomic_store(&s_last_spk_write_ms, esp_timer_get_time() / 1000LL);
    }
    return (int)sample_count;
}

int botbod_board_audio_write_rate(const int16_t *pcm_in, size_t sample_count,
                                  uint32_t sample_rate_hz) {
    if (!pcm_in || sample_count == 0) {
        return -1;
    }
    if (sample_rate_hz == 0u || sample_rate_hz == 16000u ||
        sample_rate_hz < 4000u || sample_rate_hz > 96000u) {
        return botbod_board_audio_write(pcm_in, sample_count);
    }
    if (!atomic_load(&s_speaker_enabled)) {
        return (int)sample_count;
    }

    /* 线性插值重采样至 16000 Hz（无堆分配，分块写入扬声器，消除 24 kHz / 48 kHz 下行变调） */
    size_t out_total = (size_t)(((uint64_t)sample_count * 16000ULL + (sample_rate_hz / 2u)) /
                                (uint64_t)sample_rate_hz);
    if (out_total == 0) {
        out_total = 1u;
    }
    int16_t resampled[256];
    size_t out_pos = 0;
    while (out_pos < out_total) {
        size_t chunk = out_total - out_pos;
        if (chunk > 256u) {
            chunk = 256u;
        }
        for (size_t i = 0; i < chunk; ++i) {
            uint64_t num = (uint64_t)(out_pos + i) * (uint64_t)sample_rate_hz;
            size_t idx0 = (size_t)(num / 16000ULL);
            uint32_t rem = (uint32_t)(num % 16000ULL);
            if (idx0 >= sample_count) {
                idx0 = sample_count - 1u;
            }
            size_t idx1 = (idx0 + 1u < sample_count) ? (idx0 + 1u) : idx0;
            int32_t s0 = pcm_in[idx0];
            int32_t s1 = pcm_in[idx1];
            int32_t interp = s0 + (int32_t)(((int64_t)(s1 - s0) * (int64_t)rem) / 16000LL);
            if (interp > 32767) interp = 32767;
            if (interp < -32768) interp = -32768;
            resampled[i] = (int16_t)interp;
        }
        if (botbod_board_audio_write(resampled, chunk) < 0) {
            return -1;
        }
        out_pos += chunk;
    }
    return (int)out_total;
}

void botbod_board_set_volume(int percent) {
    if (percent < 0) percent = 0;
    if (percent > 100) percent = 100;
    atomic_store(&s_volume_pct, percent);
    if (s_spk_dev && atomic_load(&s_spk_opened)) {
        audio_ctl_lock();
        esp_codec_dev_set_out_vol(s_spk_dev, percent);
        audio_ctl_unlock();
    }
}

int botbod_board_get_volume(void) {
    return atomic_load(&s_volume_pct);
}

void botbod_board_set_speaker_enabled(bool enabled) {
    atomic_store(&s_speaker_enabled, enabled);
    if (s_spk_dev && atomic_load(&s_spk_opened)) {
        audio_ctl_lock();
        esp_codec_dev_set_out_mute(s_spk_dev, !enabled);
        audio_ctl_unlock();
    }
}

bool botbod_board_get_speaker_enabled(void) {
    return atomic_load(&s_speaker_enabled);
}

void botbod_board_set_mic_gain(int gain_db) {
    if (gain_db < 0) gain_db = 0;
    if (gain_db > 36) gain_db = 36;
    atomic_store(&s_mic_gain_db, gain_db);
    if (s_mic_dev && atomic_load(&s_mic_opened)) {
        mic_ctl_lock();
        if (atomic_load(&s_mic_opened) && !atomic_load(&s_mic_muted)) {
            esp_codec_dev_set_in_gain(s_mic_dev, (float)gain_db);
        }
        mic_ctl_unlock();
    }
}

int botbod_board_get_mic_gain(void) {
    return atomic_load(&s_mic_gain_db);
}

void botbod_board_set_mic_muted(bool muted) {
    atomic_store(&s_mic_muted, muted);
    if (muted && s_mic_dev) {
        mic_ctl_lock();
        if (atomic_load(&s_mic_opened)) {
            /* 持独立麦克风互斥锁关闭编解码器输入通道，与 read/probe 严格互斥防止并发崩溃 */
            (void)esp_codec_dev_close(s_mic_dev);
            atomic_store(&s_mic_opened, false);
        }
        mic_ctl_unlock();
    }
}

bool botbod_board_get_mic_muted(void) {
    return atomic_load(&s_mic_muted);
}

float botbod_board_get_audio_level(void) {
    int64_t age_ms = (esp_timer_get_time() / 1000LL) - atomic_load(&s_audio_level_ts_ms);
    if (age_ms > 250LL) {
        return 0.0f;
    }
    return (float)atomic_load(&s_audio_level_milli) / 1000.0f;
}

int64_t botbod_board_get_last_speaker_write_ms(void) {
    return (int64_t)atomic_load(&s_last_spk_write_ms);
}

bool botbod_board_is_speaker_recent(int64_t window_ms) {
    if (window_ms <= 0) {
        return false;
    }
    int64_t age_ms = (esp_timer_get_time() / 1000LL) - atomic_load(&s_last_spk_write_ms);
    return (age_ms >= 0 && age_ms <= window_ms);
}

void botbod_board_clear_speaker_recent(void) {
    atomic_store(&s_last_spk_write_ms, -100000LL);
}

int botbod_board_audio_drain_rx(int16_t *pcm_scratch, size_t max_samples) {
    if (atomic_load(&s_mic_muted)) {
        return 0;
    }
    if (!s_mic_dev || !pcm_scratch || max_samples == 0u) {
        return -1;
    }
    if (!atomic_load(&s_mic_opened)) {
        botbod_board_audio_open(16000u);
        if (!atomic_load(&s_mic_opened)) {
            return -1;
        }
    }
    int bytes = (int)(max_samples * sizeof(int16_t));
    int codec_ret = ESP_CODEC_DEV_WRONG_STATE;
    mic_ctl_lock();
    if (!atomic_load(&s_mic_muted) && s_mic_dev && atomic_load(&s_mic_opened)) {
        codec_ret = esp_codec_dev_read(s_mic_dev, pcm_scratch, bytes);
    } else {
        mic_ctl_unlock();
        return 0;
    }
    mic_ctl_unlock();
    if (atomic_load(&s_mic_muted)) {
        return 0;
    }
    if (codec_ret != ESP_CODEC_DEV_OK) {
        return -1;
    }
    /* 仅排空 I2S RX DMA 缓冲中的扬声器回声，绝不改写全局对口型音量 */
    return (int)max_samples;
}
