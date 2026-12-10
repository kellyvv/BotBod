/*
 * Copyright (c) 2026 BotBod Contributors
 *
 * SPDX-License-Identifier: Apache-2.0
 */

#ifndef BOTBOD_ZEPHYR_APP_H_
#define BOTBOD_ZEPHYR_APP_H_

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#include "botbod_ble_proto.h"

/* 固件版本号（与 version.txt 保持一致） */
#define BOTBOD_FW_VERSION_MAJOR 1U
#define BOTBOD_FW_VERSION_MINOR 0U
#define BOTBOD_FW_VERSION_PATCH 0U

/* 默认状态机配置参数（可由 Kconfig 宏覆写） */
#ifndef CONFIG_BOTBOD_DEFAULT_BOT_COUNT
#define CONFIG_BOTBOD_DEFAULT_BOT_COUNT 4U
#endif
#ifndef CONFIG_BOTBOD_DEBOUNCE_MS
#define CONFIG_BOTBOD_DEBOUNCE_MS 30U
#endif
#ifndef CONFIG_BOTBOD_DOUBLE_PRESS_WINDOW_MS
#define CONFIG_BOTBOD_DOUBLE_PRESS_WINDOW_MS 400U
#endif
#ifndef CONFIG_BOTBOD_LONG_PRESS_MS
#define CONFIG_BOTBOD_LONG_PRESS_MS 800U
#endif
#ifndef CONFIG_BOTBOD_APPROVAL_TIMEOUT_MS
#define CONFIG_BOTBOD_APPROVAL_TIMEOUT_MS 60000U
#endif
#ifndef CONFIG_BOTBOD_OFFLINE_RING_CAPACITY
#define CONFIG_BOTBOD_OFFLINE_RING_CAPACITY 16U
#endif
#ifndef CONFIG_BOTBOD_OFFLINE_SEG_MAX_BYTES
#define CONFIG_BOTBOD_OFFLINE_SEG_MAX_BYTES 2048U
#endif

#define BB_OFFLINE_RING_CAPACITY ((size_t)CONFIG_BOTBOD_OFFLINE_RING_CAPACITY)
#define BB_OFFLINE_SEG_MAX_BYTES ((size_t)CONFIG_BOTBOD_OFFLINE_SEG_MAX_BYTES)
#define BB_QUEUE_ACK_CLEAR_ALL ((uint16_t)0xFFFFU)

/* 挂件运行模式枚举 */
typedef enum {
	BB_APP_MODE_IDLE = 0U,
	BB_APP_MODE_RECORDING = 1U,
	BB_APP_MODE_APPROVAL_PENDING = 2U,
	BB_APP_MODE_BOT_SELECT = 3U,
	BB_APP_MODE_RECOVERY = 0xFFU,
} bb_app_mode_t;

/* 物理审批三态及超时闭锁决策结果 */
typedef enum {
	BB_APPROVAL_NONE = 0U,
	BB_APPROVAL_APPROVED = 1U,
	BB_APPROVAL_DENIED = 2U,
	BB_APPROVAL_TIMED_OUT = 3U,
} bb_approval_decision_t;

/* 离线音频段环形缓冲元数据与真实载荷项 */
typedef struct {
	bool occupied;
	uint16_t segment_id;
	uint32_t total_bytes;
	uint16_t frame_count;
	uint64_t recorded_at_ms;
	uint32_t stored_bytes;
	uint8_t data[BB_OFFLINE_SEG_MAX_BYTES];
} bb_offline_segment_meta_t;

/* 蓝牙 GATT 与安全存储回调抽象（脱离具体硬件驱动，不在结构体持久化明文主密钥） */
typedef struct {
	void *user_data;
	int (*notify_control)(void *user_data, const uint8_t *frame, size_t len);
	int (*notify_data)(void *user_data, const uint8_t *frame, size_t len);
	int (*notify_console)(void *user_data, const char *text, size_t len);
	/* 按需从硬件安全区读取 32 字节预共享主密钥；返回 true 表示已配网 */
	bool (*read_device_secret)(void *user_data, uint8_t out_secret[BBP_BLE_AUTH_PSK_LEN]);
	/* 从硬件真随机数发生器填充指定字节长度 */
	bool (*fill_random)(void *user_data, uint8_t *out_buf, size_t len);
} bb_app_gatt_callbacks_t;

/* 自主超低功耗挂件完整运行状态（严禁存放任何预共享密钥或认证凭据） */
typedef struct {
	bb_app_mode_t mode;
	bb_approval_decision_t last_decision;
	uint8_t active_bot;
	uint8_t bot_count;
	uint8_t battery_pct;

	/* 连接与认证门控态 */
	char device_id[65];
	uint16_t att_mtu;
	bool ble_connected;
	bool ble_authenticated;
	bool recovery_mode;
	bool auth_challenge_pending;
	uint8_t pending_challenge[BBP_BLE_AUTH_CHALLENGE_LEN];
	uint8_t pending_dev_rnd[BBP_BLE_AUTH_NONCE_LEN];
	bbp_ble_sealer_t sealer;

	/* 安全策略与运行遥测 */
	bool reset_hold_allowed;
	bool safe_hold_allowed;
	bool update_live;
	bool healthy;
	bool setup_complete;
	uint32_t reset_cause;
	uint32_t press_taken_count;
	uint32_t wdt_feed_count;
	uint32_t peer_restart_count;

	/* 审批上下文与超时闭锁截止时间 */
	char pending_approval_id[BBP_BLE_APPROVAL_ID_MAX + 1U];
	uint64_t approval_deadline_ms;

	/* 按键消抖、长按推键与双按切智能体状态 */
	bool button_down;
	bool button_has_edge;
	uint64_t last_edge_ms;
	uint64_t press_start_ms;
	bool long_press_emitted;
	bool pending_single_tap;
	uint64_t last_short_release_ms;
	uint16_t active_audio_seq;
	uint32_t active_recording_bytes;
	uint16_t active_recording_frames;
	uint32_t active_recording_stored;
	uint8_t active_recording_buf[BB_OFFLINE_SEG_MAX_BYTES];

	/* 离线音频段环形缓冲状态 */
	bb_offline_segment_meta_t offline_ring[BB_OFFLINE_RING_CAPACITY];
	size_t offline_head;
	size_t offline_tail;
	uint16_t offline_count;
	uint16_t next_segment_id;
	uint32_t offline_overflow_count;

	/* 蓝牙 GATT 发送回调 */
	bb_app_gatt_callbacks_t gatt_cb;
} bb_zephyr_app_t;

/* 初始化与配置接口 */
void bb_app_init(bb_zephyr_app_t *app, const bb_app_gatt_callbacks_t *callbacks);
void bb_app_set_device_id(bb_zephyr_app_t *app, const char *device_id);
void bb_app_set_att_mtu(bb_zephyr_app_t *app, uint16_t att_mtu);
void bb_app_set_mode(bb_zephyr_app_t *app, bb_app_mode_t mode);
void bb_app_set_bot_count(bb_zephyr_app_t *app, uint8_t count);
void bb_app_set_active_bot(bb_zephyr_app_t *app, uint8_t index);
void bb_app_set_battery_pct(bb_zephyr_app_t *app, uint8_t battery_pct);
void bb_app_set_reset_hold_allowed(bb_zephyr_app_t *app, bool allowed);
void bb_app_set_safe_hold_allowed(bb_zephyr_app_t *app, bool allowed);
void bb_app_set_update_live(bb_zephyr_app_t *app, bool live);
void bb_app_set_recovery_mode(bb_zephyr_app_t *app, bool enabled);

/* 安全重置门控与遥测通知接口 */
bool bb_app_reset_hold_allowed(const bb_zephyr_app_t *app);
bool bb_app_safe_hold_allowed(const bb_zephyr_app_t *app);
bool bb_app_update_live(const bb_zephyr_app_t *app);
bool bb_app_cold_boot_reset_permitted(const bb_zephyr_app_t *app, bool cold_boot);
void bb_app_mark_healthy(bb_zephyr_app_t *app);
void bb_app_set_setup_state(bb_zephyr_app_t *app, bool complete);
uint32_t bb_app_record_reset_cause(bb_zephyr_app_t *app, uint32_t hw_cause);
void bb_app_feed_wdt(bb_zephyr_app_t *app);
void bb_app_notify_peer_restart(bb_zephyr_app_t *app);

/* 审批进入与周期时间推进（负责超时闭锁、长按触发与双按窗口收口） */
bool bb_app_enter_approval(bb_zephyr_app_t *app, const char *approval_id,
			   uint16_t ttl_seconds, uint64_t now_ms);
void bb_app_tick(bb_zephyr_app_t *app, uint64_t now_ms);

/* 物理按键抢占与完整边沿事件入口（含硬件防伪造与软件消抖） */
bool bb_app_press_take(bb_zephyr_app_t *app, bool real, bool injected_counts, uint64_t now_ms);
bool bb_app_on_button_edge(bb_zephyr_app_t *app, bool pressed, uint64_t now_ms,
			   bool real, bool injected_counts);

/* 录音音频分片上报（在线直发 BBP-BLE 音频帧，离线自动累计待入环形队列） */
bool bb_app_record_audio_chunk(bb_zephyr_app_t *app, const uint8_t *audio_data,
			       size_t audio_len, uint64_t now_ms);

/* 离线音频段环形缓冲接口 */
uint16_t bb_app_offline_segment_count(const bb_zephyr_app_t *app);
bool bb_app_offline_enqueue_segment(bb_zephyr_app_t *app, uint32_t total_bytes,
				    uint16_t frame_count, uint64_t recorded_at_ms,
				    uint16_t *out_segment_id);
bool bb_app_offline_ack_segment(bb_zephyr_app_t *app, uint16_t segment_id);
const bb_offline_segment_meta_t *bb_app_offline_peek_oldest(const bb_zephyr_app_t *app);

/* 受控串口调试命令全词白名单接口（仅解锁后可用，严禁前缀匹配） */
bool bb_app_console_command(bb_zephyr_app_t *app, bool unlocked, const char *cmd,
			    uint64_t now_ms, char *out, size_t out_len);

/* BLE GATT 生命周期与下行控制帧处理抽象 */
void bb_app_gatt_on_connect(bb_zephyr_app_t *app);
void bb_app_gatt_on_disconnect(bb_zephyr_app_t *app);
void bb_app_gatt_set_authenticated(bb_zephyr_app_t *app, bool authenticated);
bbp_ble_rc_t bb_app_gatt_on_control_rx(bb_zephyr_app_t *app, const uint8_t *raw,
				       size_t raw_len, uint64_t now_ms);

#endif /* BOTBOD_ZEPHYR_APP_H_ */
