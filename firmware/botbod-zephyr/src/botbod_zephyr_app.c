/*
 * Copyright (c) 2026 BotBod Contributors
 *
 * SPDX-License-Identifier: Apache-2.0
 */

#include "botbod_zephyr_app.h"

#include <stdio.h>
#include <string.h>

#ifdef __ZEPHYR__
#include <zephyr/kernel.h>
#include <zephyr/logging/log.h>
LOG_MODULE_REGISTER(botbod_zephyr_app, CONFIG_BOTBOD_LOG_LEVEL);
#else
#ifndef ARG_UNUSED
#define ARG_UNUSED(x) (void)(x)
#endif
static inline void bb_host_log_noop(const char *fmt, ...)
{
	(void)fmt;
}
#ifndef LOG_INF
#define LOG_INF(...) bb_host_log_noop(__VA_ARGS__)
#endif
#ifndef LOG_WRN
#define LOG_WRN(...) bb_host_log_noop(__VA_ARGS__)
#endif
#ifndef snprintk
#define snprintk snprintf
#endif
#endif

/* 串口调试命令分类白名单（供静态安全扫描器全量双向核对） */
typedef enum {
	BB_CONSOLE_CLASS_CHANGE = 1,
} bb_console_word_class_t;

typedef struct {
	const char *word;
	bb_console_word_class_t word_class;
} bb_console_word_entry_t;

static const bb_console_word_entry_t k_bb_console_words[] = {
	{ "botbod status", BB_CONSOLE_CLASS_CHANGE },
	{ "botbod bot next", BB_CONSOLE_CLASS_CHANGE },
	{ "botbod bot prev", BB_CONSOLE_CLASS_CHANGE },
	{ "botbod approve", BB_CONSOLE_CLASS_CHANGE },
	{ "botbod deny", BB_CONSOLE_CLASS_CHANGE },
	{ "botbod offline count", BB_CONSOLE_CLASS_CHANGE },
};

#if defined(CONFIG_BOTBOD_SAFE_HOLD) && (CONFIG_BOTBOD_SAFE_HOLD)
#define BB_DEFAULT_SAFE_HOLD_ALLOWED true
#else
#define BB_DEFAULT_SAFE_HOLD_ALLOWED false
#endif

#define BB_MIN_ATT_MTU 100U
#define BB_DEFAULT_ATT_MTU 247U

static size_t calc_max_audio_chunk_bytes(const bb_zephyr_app_t *app)
{
	uint16_t mtu = (app != NULL && app->att_mtu >= BB_MIN_ATT_MTU)
			       ? app->att_mtu
			       : (uint16_t)BB_DEFAULT_ATT_MTU;
	size_t att_cap;
	size_t overhead;

	if (mtu > BB_DEFAULT_ATT_MTU) {
		mtu = (uint16_t)BB_DEFAULT_ATT_MTU;
	}
	att_cap = (size_t)mtu - 3U;
	if (att_cap > BBP_BLE_MAX_FRAME_LEN) {
		att_cap = BBP_BLE_MAX_FRAME_LEN;
	}
	overhead = BBP_BLE_HEADER_LEN + BBP_BLE_AUDIO_SEQ_LEN;
	if (app != NULL && app->ble_authenticated && app->sealer.initialized) {
		overhead += BBP_BLE_SEAL_TAG_LEN;
	}
	if (att_cap <= overhead) {
		return 1U;
	}
	return att_cap - overhead;
}

static uint8_t normalize_bot_count(uint8_t count)
{
	return count == 0U ? 1U : count;
}

static size_t app_strnlen(const char *s, size_t max_len)
{
	size_t n = 0U;

	while (n < max_len && s[n] != '\0') {
		n++;
	}
	return n;
}

static void emit_control_frame_raw(bb_zephyr_app_t *app, const uint8_t *frame, size_t len,
				   bool force_plain)
{
	if (app == NULL || !app->ble_connected || app->gatt_cb.notify_control == NULL) {
		return;
	}
	if (!force_plain && app->ble_authenticated && app->sealer.initialized) {
		uint8_t sealed[BBP_BLE_MAX_FRAME_LEN];
		size_t sealed_len = 0U;

		if (bbp_ble_sealer_seal_raw_frame(&app->sealer, frame, len,
						  sealed, sizeof(sealed), &sealed_len) ==
		    BBP_BLE_OK) {
			(void)app->gatt_cb.notify_control(app->gatt_cb.user_data, sealed,
							  sealed_len);
		}
		return;
	}
	(void)app->gatt_cb.notify_control(app->gatt_cb.user_data, frame, len);
}

static void emit_control_frame(bb_zephyr_app_t *app, const uint8_t *frame, size_t len)
{
	emit_control_frame_raw(app, frame, len, false);
}

static void emit_data_frame(bb_zephyr_app_t *app, const uint8_t *frame, size_t len)
{
	if (app == NULL || !app->ble_connected || app->gatt_cb.notify_data == NULL) {
		return;
	}
	if (app->ble_authenticated && app->sealer.initialized) {
		uint8_t sealed[BBP_BLE_MAX_FRAME_LEN];
		size_t sealed_len = 0U;

		if (bbp_ble_sealer_seal_raw_frame(&app->sealer, frame, len,
						  sealed, sizeof(sealed), &sealed_len) ==
		    BBP_BLE_OK) {
			(void)app->gatt_cb.notify_data(app->gatt_cb.user_data, sealed, sealed_len);
		}
		return;
	}
	(void)app->gatt_cb.notify_data(app->gatt_cb.user_data, frame, len);
}

static void emit_gesture(bb_zephyr_app_t *app, bbp_ble_gesture_t gesture)
{
	uint8_t buf[BBP_BLE_MAX_FRAME_LEN];
	size_t out_len = 0U;

	if (bbp_ble_encode_gesture(gesture, false, 0U, 0U, buf, sizeof(buf), &out_len) ==
	    BBP_BLE_OK) {
		emit_control_frame(app, buf, out_len);
	}
}

static void emit_status_opts(bb_zephyr_app_t *app, bool force_plain)
{
	uint8_t buf[BBP_BLE_MAX_FRAME_LEN];
	size_t out_len = 0U;
	bbp_ble_status_t status;
	uint8_t sflags = 0U;

	if (app == NULL) {
		return;
	}
	if (app->recovery_mode) {
		sflags |= BBP_BLE_STATUS_FLAG_RECOVERY;
	}
	if (app->ble_authenticated) {
		sflags |= BBP_BLE_STATUS_FLAG_AUTHENTICATED;
	}
	if (app->reset_hold_allowed) {
		sflags |= BBP_BLE_STATUS_FLAG_RESET_ALLOWED;
	}

	status.battery_pct = app->battery_pct;
	status.fw_major = (uint8_t)BOTBOD_FW_VERSION_MAJOR;
	status.fw_minor = (uint8_t)BOTBOD_FW_VERSION_MINOR;
	status.fw_patch = (uint8_t)BOTBOD_FW_VERSION_PATCH;
	/* 未认证前向对端隐匿离线音频段真实数量 */
	status.offline_segments = app->ble_authenticated ? app->offline_count : 0U;
	status.mode = (uint8_t)(app->recovery_mode ? BB_APP_MODE_RECOVERY : app->mode);
	status.error_code = 0U;
	status.active_bot = app->active_bot;
	status.status_flags = sflags;

	if (bbp_ble_encode_status(&status, 0U, buf, sizeof(buf), &out_len) == BBP_BLE_OK) {
		emit_control_frame_raw(app, buf, out_len, force_plain);
	}
}

static void emit_status(bb_zephyr_app_t *app)
{
	emit_status_opts(app, false);
}

static void emit_error_opts(bb_zephyr_app_t *app, uint8_t origin_type, uint16_t err_code,
			    const char *detail, bool force_plain)
{
	uint8_t buf[BBP_BLE_MAX_FRAME_LEN];
	size_t out_len = 0U;
	bbp_ble_error_payload_t err;

	memset(&err, 0, sizeof(err));
	err.origin_frame_type = origin_type;
	err.error_code = err_code;
	if (detail != NULL) {
		(void)snprintk(err.detail, sizeof(err.detail), "%s", detail);
	}
	if (bbp_ble_encode_error(&err, 0U, buf, sizeof(buf), &out_len) == BBP_BLE_OK) {
		emit_control_frame_raw(app, buf, out_len, force_plain);
	}
}

static void emit_error(bb_zephyr_app_t *app, uint8_t origin_type, uint16_t err_code,
		       const char *detail)
{
	emit_error_opts(app, origin_type, err_code, detail, false);
}

static void emit_bot_switch_result(bb_zephyr_app_t *app, bbp_ble_bot_action_t action,
				   const char *bot_id)
{
	uint8_t buf[BBP_BLE_MAX_FRAME_LEN];
	size_t out_len = 0U;
	bbp_ble_bot_switch_t sw;

	memset(&sw, 0, sizeof(sw));
	sw.action = action;
	sw.bot_index = app->active_bot;
	if (bot_id != NULL) {
		(void)snprintk(sw.bot_id, sizeof(sw.bot_id), "%s", bot_id);
	}
	if (bbp_ble_encode_bot_switch(&sw, 0U, buf, sizeof(buf), &out_len) == BBP_BLE_OK) {
		emit_control_frame(app, buf, out_len);
	}
}

static bool expire_approval_if_needed(bb_zephyr_app_t *app, uint64_t now_ms)
{
	if (app == NULL || app->mode != BB_APP_MODE_APPROVAL_PENDING) {
		return false;
	}
	if (app->approval_deadline_ms > 0U && now_ms > app->approval_deadline_ms) {
		app->last_decision = BB_APPROVAL_TIMED_OUT;
		app->mode = BB_APP_MODE_IDLE;
		app->pending_approval_id[0] = '\0';
		app->approval_deadline_ms = 0U;
		LOG_WRN("botbod: approval expired, fail-closed deny");
		emit_gesture(app, BBP_BLE_GESTURE_APPROVAL_DENY);
		return true;
	}
	return false;
}

static void finish_recording(bb_zephyr_app_t *app, uint64_t now_ms)
{
	if (app->mode != BB_APP_MODE_RECORDING) {
		return;
	}
	if (app->ble_connected) {
		uint8_t eos_buf[BBP_BLE_MAX_FRAME_LEN];
		size_t eos_len = 0U;

		if (bbp_ble_encode_audio_chunk(app->active_audio_seq, NULL, 0U,
					       BBP_BLE_FLAG_END_OF_STREAM,
					       eos_buf, sizeof(eos_buf), &eos_len) ==
		    BBP_BLE_OK) {
			emit_data_frame(app, eos_buf, eos_len);
		}
		emit_gesture(app, BBP_BLE_GESTURE_PTT_RELEASE);
	} else if (app->active_recording_bytes > 0U) {
		uint16_t seg_id = 0U;

		if (bb_app_offline_enqueue_segment(app, app->active_recording_bytes,
						   app->active_recording_frames,
						   now_ms, &seg_id)) {
			size_t idx = (app->offline_tail + BB_OFFLINE_RING_CAPACITY - 1U) %
				     BB_OFFLINE_RING_CAPACITY;
			bb_offline_segment_meta_t *slot = &app->offline_ring[idx];

			if (slot->occupied && slot->segment_id == seg_id &&
			    app->active_recording_stored > 0U) {
				size_t copy_n = app->active_recording_stored;

				if (copy_n > BB_OFFLINE_SEG_MAX_BYTES) {
					copy_n = BB_OFFLINE_SEG_MAX_BYTES;
				}
				memcpy(slot->data, app->active_recording_buf, copy_n);
				slot->stored_bytes = (uint32_t)copy_n;
			}
		}
	}

	app->active_audio_seq = 0U;
	app->active_recording_bytes = 0U;
	app->active_recording_frames = 0U;
	app->active_recording_stored = 0U;
	app->mode = BB_APP_MODE_IDLE;
}

void bb_app_init(bb_zephyr_app_t *app, const bb_app_gatt_callbacks_t *callbacks)
{
	if (app == NULL) {
		return;
	}
	memset(app, 0, sizeof(*app));
	(void)snprintk(app->device_id, sizeof(app->device_id), "bb-pendant-01");
	app->att_mtu = (uint16_t)BB_DEFAULT_ATT_MTU;
	app->mode = BB_APP_MODE_IDLE;
	app->last_decision = BB_APPROVAL_NONE;
	app->active_bot = 0U;
	app->bot_count = (uint8_t)CONFIG_BOTBOD_DEFAULT_BOT_COUNT;
	app->battery_pct = 100U;
	app->reset_hold_allowed = false;
	app->safe_hold_allowed = BB_DEFAULT_SAFE_HOLD_ALLOWED;
	app->next_segment_id = 1U;
	if (callbacks != NULL) {
		app->gatt_cb = *callbacks;
	}
}

void bb_app_set_device_id(bb_zephyr_app_t *app, const char *device_id)
{
	size_t n;

	if (app == NULL || device_id == NULL) {
		return;
	}
	n = app_strnlen(device_id, sizeof(app->device_id) - 1U);
	if (n == 0U) {
		return;
	}
	memcpy(app->device_id, device_id, n);
	app->device_id[n] = '\0';
}

void bb_app_set_att_mtu(bb_zephyr_app_t *app, uint16_t att_mtu)
{
	if (app == NULL) {
		return;
	}
	if (att_mtu < BB_MIN_ATT_MTU) {
		app->att_mtu = (uint16_t)BB_MIN_ATT_MTU;
	} else if (att_mtu > BB_DEFAULT_ATT_MTU) {
		app->att_mtu = (uint16_t)BB_DEFAULT_ATT_MTU;
	} else {
		app->att_mtu = att_mtu;
	}
}

void bb_app_set_mode(bb_zephyr_app_t *app, bb_app_mode_t mode)
{
	if (app == NULL) {
		return;
	}
	app->mode = mode;
}

void bb_app_set_bot_count(bb_zephyr_app_t *app, uint8_t count)
{
	uint8_t normalized;

	if (app == NULL) {
		return;
	}
	normalized = normalize_bot_count(count);
	app->bot_count = normalized;
	if (app->active_bot >= normalized) {
		app->active_bot = 0U;
	}
}

void bb_app_set_active_bot(bb_zephyr_app_t *app, uint8_t index)
{
	uint8_t normalized;

	if (app == NULL) {
		return;
	}
	normalized = normalize_bot_count(app->bot_count);
	app->bot_count = normalized;
	app->active_bot = (uint8_t)(index % normalized);
}

void bb_app_set_battery_pct(bb_zephyr_app_t *app, uint8_t battery_pct)
{
	if (app == NULL) {
		return;
	}
	app->battery_pct = battery_pct > 100U ? 100U : battery_pct;
}

void bb_app_set_reset_hold_allowed(bb_zephyr_app_t *app, bool allowed)
{
	if (app == NULL) {
		return;
	}
	app->reset_hold_allowed = allowed;
}

void bb_app_set_safe_hold_allowed(bb_zephyr_app_t *app, bool allowed)
{
	if (app == NULL) {
		return;
	}
	app->safe_hold_allowed = allowed;
}

void bb_app_set_update_live(bb_zephyr_app_t *app, bool live)
{
	if (app == NULL) {
		return;
	}
	app->update_live = live;
}

void bb_app_set_recovery_mode(bb_zephyr_app_t *app, bool enabled)
{
	if (app == NULL) {
		return;
	}
	app->recovery_mode = enabled;
	if (enabled) {
		app->ble_authenticated = false;
		app->mode = BB_APP_MODE_RECOVERY;
	} else if (app->mode == BB_APP_MODE_RECOVERY) {
		app->mode = BB_APP_MODE_IDLE;
	}
}

bool bb_app_reset_hold_allowed(const bb_zephyr_app_t *app)
{
	return app != NULL && app->reset_hold_allowed;
}

bool bb_app_safe_hold_allowed(const bb_zephyr_app_t *app)
{
	return app != NULL && app->safe_hold_allowed;
}

bool bb_app_update_live(const bb_zephyr_app_t *app)
{
	return app != NULL && app->update_live;
}

bool bb_app_cold_boot_reset_permitted(const bb_zephyr_app_t *app, bool cold_boot)
{
	if (app == NULL || !cold_boot) {
		return false;
	}
	return app->reset_hold_allowed;
}

void bb_app_mark_healthy(bb_zephyr_app_t *app)
{
	if (app == NULL) {
		return;
	}
	app->healthy = true;
	LOG_INF("botbod: pendant healthy");
}

void bb_app_set_setup_state(bb_zephyr_app_t *app, bool complete)
{
	if (app == NULL) {
		return;
	}
	app->setup_complete = complete;
	LOG_INF("botbod: setup state=%u", complete ? 1U : 0U);
}

uint32_t bb_app_record_reset_cause(bb_zephyr_app_t *app, uint32_t hw_cause)
{
	if (app == NULL) {
		return hw_cause;
	}
	app->reset_cause = hw_cause;
	LOG_INF("botbod: reset cause=%u", (unsigned int)hw_cause);
	return hw_cause;
}

void bb_app_feed_wdt(bb_zephyr_app_t *app)
{
	if (app == NULL) {
		return;
	}
	app->wdt_feed_count++;
}

void bb_app_notify_peer_restart(bb_zephyr_app_t *app)
{
	if (app == NULL) {
		return;
	}
	app->peer_restart_count++;
	LOG_WRN("botbod: peer restart notified");
}

bool bb_app_enter_approval(bb_zephyr_app_t *app, const char *approval_id,
			   uint16_t ttl_seconds, uint64_t now_ms)
{
	size_t id_len;
	uint64_t ttl_ms;

	if (app == NULL || approval_id == NULL || app->recovery_mode) {
		return false;
	}
	id_len = app_strnlen(approval_id, BBP_BLE_APPROVAL_ID_MAX + 1U);
	if (id_len == 0U || id_len > BBP_BLE_APPROVAL_ID_MAX) {
		return false;
	}
	if (ttl_seconds == 0U) {
		ttl_ms = (uint64_t)CONFIG_BOTBOD_APPROVAL_TIMEOUT_MS;
	} else {
		ttl_ms = (uint64_t)ttl_seconds * 1000U;
	}

	memcpy(app->pending_approval_id, approval_id, id_len);
	app->pending_approval_id[id_len] = '\0';
	app->approval_deadline_ms = now_ms + ttl_ms;
	app->last_decision = BB_APPROVAL_NONE;
	app->mode = BB_APP_MODE_APPROVAL_PENDING;
	app->pending_single_tap = false;
	LOG_INF("botbod: entered approval pending");
	return true;
}

void bb_app_tick(bb_zephyr_app_t *app, uint64_t now_ms)
{
	if (app == NULL || app->recovery_mode) {
		return;
	}

	/* 1. 审批超时故障闭锁优先检查 */
	if (expire_approval_if_needed(app, now_ms)) {
		return;
	}

	/* 2. 持续按住达到长按阈值：待审批态触发拒绝，待机态触发长按推键对讲 */
	if (app->button_down && !app->long_press_emitted &&
	    now_ms >= app->press_start_ms &&
	    (now_ms - app->press_start_ms) >= (uint64_t)CONFIG_BOTBOD_LONG_PRESS_MS) {
		app->long_press_emitted = true;
		if (app->mode == BB_APP_MODE_APPROVAL_PENDING) {
			app->last_decision = BB_APPROVAL_DENIED;
			app->mode = BB_APP_MODE_IDLE;
			app->pending_approval_id[0] = '\0';
			app->approval_deadline_ms = 0U;
			app->press_taken_count++;
			emit_gesture(app, BBP_BLE_GESTURE_APPROVAL_DENY);
			LOG_INF("botbod: long press denied approval");
			return;
		}
		if (app->mode == BB_APP_MODE_IDLE) {
			app->pending_single_tap = false;
			app->mode = BB_APP_MODE_RECORDING;
			app->active_audio_seq = 0U;
			app->active_recording_bytes = 0U;
			app->active_recording_frames = 0U;
			emit_gesture(app, BBP_BLE_GESTURE_PTT_PRESS);
			LOG_INF("botbod: started ptt recording");
			return;
		}
	}

	/* 3. 双按窗口过期，清空单按待配对标记 */
	if (!app->button_down && app->pending_single_tap &&
	    now_ms >= app->last_short_release_ms &&
	    (now_ms - app->last_short_release_ms) > (uint64_t)CONFIG_BOTBOD_DOUBLE_PRESS_WINDOW_MS) {
		app->pending_single_tap = false;
	}
}

bool bb_app_press_take(bb_zephyr_app_t *app, bool real, bool injected_counts, uint64_t now_ms)
{
	if (app == NULL || app->recovery_mode) {
		return false;
	}
	/* 首道防线：发布态非真实物理中断按键且未授权注入时无条件屏蔽 */
	if (!(real || injected_counts)) {
		return false;
	}
	if (expire_approval_if_needed(app, now_ms)) {
		return false;
	}

	if (app->mode == BB_APP_MODE_APPROVAL_PENDING) {
		app->last_decision = BB_APPROVAL_APPROVED;
		app->mode = BB_APP_MODE_IDLE;
		app->pending_approval_id[0] = '\0';
		app->approval_deadline_ms = 0U;
		app->press_taken_count++;
		emit_gesture(app, BBP_BLE_GESTURE_APPROVAL_APPROVE);
		LOG_INF("botbod: press accepted for physical approval");
		return true;
	}

	if (app->mode == BB_APP_MODE_BOT_SELECT) {
		uint8_t count = normalize_bot_count(app->bot_count);

		app->bot_count = count;
		app->active_bot = (uint8_t)((app->active_bot + 1U) % count);
		app->press_taken_count++;
		emit_gesture(app, BBP_BLE_GESTURE_BOT_NEXT);
		emit_bot_switch_result(app, BBP_BLE_BOT_ACTION_NEXT, NULL);
		LOG_INF("botbod: press switched active bot=%u",
			(unsigned int)app->active_bot);
		return true;
	}

	return false;
}

bool bb_app_on_button_edge(bb_zephyr_app_t *app, bool pressed, uint64_t now_ms,
			   bool real, bool injected_counts)
{
	if (app == NULL || app->recovery_mode) {
		return false;
	}
	if (!(real || injected_counts)) {
		return false;
	}

	/* 软件消抖门控：过滤短于消抖间隔的抖动毛刺 */
	if (app->button_has_edge) {
		if (now_ms < app->last_edge_ms ||
		    (now_ms - app->last_edge_ms) < (uint64_t)CONFIG_BOTBOD_DEBOUNCE_MS) {
			return false;
		}
	}
	if (app->button_down == pressed) {
		return false;
	}

	app->button_has_edge = true;
	app->last_edge_ms = now_ms;
	app->button_down = pressed;

	if (expire_approval_if_needed(app, now_ms)) {
		if (!pressed) {
			app->long_press_emitted = false;
		}
		return true;
	}

	if (pressed) {
		app->press_start_ms = now_ms;
		app->long_press_emitted = false;

		if (app->mode == BB_APP_MODE_BOT_SELECT) {
			(void)bb_app_press_take(app, real, injected_counts, now_ms);
		}
		return true;
	}

	/* 松开边沿处理 */
	if (app->mode == BB_APP_MODE_RECORDING) {
		finish_recording(app, now_ms);
		app->long_press_emitted = false;
		return true;
	}

	if (app->long_press_emitted) {
		app->long_press_emitted = false;
		return true;
	}

	/* 待审批态：未触发长按拒绝时，短按释放确认审批通过 */
	if (app->mode == BB_APP_MODE_APPROVAL_PENDING) {
		(void)bb_app_press_take(app, real, injected_counts, now_ms);
		return true;
	}

	/* 待机态短按释放：窗口内第二次短按触发双按切换云端智能体 */
	if (app->mode == BB_APP_MODE_IDLE) {
		if (app->pending_single_tap &&
		    now_ms >= app->last_short_release_ms &&
		    (now_ms - app->last_short_release_ms) <=
			    (uint64_t)CONFIG_BOTBOD_DOUBLE_PRESS_WINDOW_MS) {
			uint8_t count = normalize_bot_count(app->bot_count);

			app->pending_single_tap = false;
			app->bot_count = count;
			app->active_bot = (uint8_t)((app->active_bot + 1U) % count);
			app->press_taken_count++;
			emit_gesture(app, BBP_BLE_GESTURE_DOUBLE_PRESS);
			emit_gesture(app, BBP_BLE_GESTURE_BOT_NEXT);
			emit_bot_switch_result(app, BBP_BLE_BOT_ACTION_NEXT, NULL);
			LOG_INF("botbod: double press switched active bot=%u",
				(unsigned int)app->active_bot);
		} else {
			app->pending_single_tap = true;
			app->last_short_release_ms = now_ms;
		}
	}

	return true;
}

bool bb_app_record_audio_chunk(bb_zephyr_app_t *app, const uint8_t *audio_data,
			       size_t audio_len, uint64_t now_ms)
{
	ARG_UNUSED(now_ms);

	if (app == NULL || app->mode != BB_APP_MODE_RECORDING) {
		return false;
	}
	if (audio_data == NULL || audio_len == 0U || audio_len > BBP_BLE_MAX_AUDIO_DATA_LEN) {
		return false;
	}

	app->active_recording_bytes += (uint32_t)audio_len;
	app->active_recording_frames++;

	if (app->ble_connected) {
		size_t max_chunk = calc_max_audio_chunk_bytes(app);
		size_t offset = 0U;

		while (offset < audio_len) {
			uint8_t buf[BBP_BLE_MAX_FRAME_LEN];
			size_t out_len = 0U;
			size_t remain = audio_len - offset;
			size_t piece = remain < max_chunk ? remain : max_chunk;

			if (bbp_ble_encode_audio_chunk(app->active_audio_seq, audio_data + offset,
						       piece, 0U, buf, sizeof(buf), &out_len) !=
			    BBP_BLE_OK) {
				return false;
			}
			app->active_audio_seq++;
			emit_data_frame(app, buf, out_len);
			offset += piece;
		}
	} else {
		/* 离线状态下真实保存音频载荷字节，等待认证伴侣拉取回放 */
		if (app->active_recording_stored < BB_OFFLINE_SEG_MAX_BYTES) {
			size_t space = BB_OFFLINE_SEG_MAX_BYTES - app->active_recording_stored;
			size_t copy_n = audio_len < space ? audio_len : space;

			memcpy(app->active_recording_buf + app->active_recording_stored,
			       audio_data, copy_n);
			app->active_recording_stored += (uint32_t)copy_n;
		}
	}
	return true;
}

uint16_t bb_app_offline_segment_count(const bb_zephyr_app_t *app)
{
	return app != NULL ? app->offline_count : 0U;
}

bool bb_app_offline_enqueue_segment(bb_zephyr_app_t *app, uint32_t total_bytes,
				    uint16_t frame_count, uint64_t recorded_at_ms,
				    uint16_t *out_segment_id)
{
	bb_offline_segment_meta_t *slot;
	uint16_t seg_id;

	if (app == NULL || total_bytes == 0U) {
		return false;
	}

	/* 环形缓冲满时按最旧淘汰策略前进头指针，保持总容量恒定 */
	if (app->offline_count >= (uint16_t)BB_OFFLINE_RING_CAPACITY) {
		app->offline_ring[app->offline_head].occupied = false;
		app->offline_head = (app->offline_head + 1U) % BB_OFFLINE_RING_CAPACITY;
		app->offline_count--;
		app->offline_overflow_count++;
	}

	seg_id = app->next_segment_id++;
	if (app->next_segment_id == 0U || app->next_segment_id == BB_QUEUE_ACK_CLEAR_ALL) {
		app->next_segment_id = 1U;
	}

	slot = &app->offline_ring[app->offline_tail];
	memset(slot, 0, sizeof(*slot));
	slot->occupied = true;
	slot->segment_id = seg_id;
	slot->total_bytes = total_bytes;
	slot->frame_count = frame_count;
	slot->recorded_at_ms = recorded_at_ms;
	slot->stored_bytes = 0U;

	app->offline_tail = (app->offline_tail + 1U) % BB_OFFLINE_RING_CAPACITY;
	app->offline_count++;

	if (out_segment_id != NULL) {
		*out_segment_id = seg_id;
	}
	return true;
}

const bb_offline_segment_meta_t *bb_app_offline_peek_oldest(const bb_zephyr_app_t *app)
{
	if (app == NULL || app->offline_count == 0U) {
		return NULL;
	}
	if (!app->offline_ring[app->offline_head].occupied) {
		return NULL;
	}
	return &app->offline_ring[app->offline_head];
}

bool bb_app_offline_ack_segment(bb_zephyr_app_t *app, uint16_t segment_id)
{
	if (app == NULL) {
		return false;
	}
	if (segment_id == BB_QUEUE_ACK_CLEAR_ALL) {
		memset(app->offline_ring, 0, sizeof(app->offline_ring));
		app->offline_head = 0U;
		app->offline_tail = 0U;
		app->offline_count = 0U;
		return true;
	}
	if (app->offline_count == 0U) {
		return false;
	}
	/* 严格按 FIFO 头部序号匹配确认，防止错序误删未送达录音 */
	if (!app->offline_ring[app->offline_head].occupied ||
	    app->offline_ring[app->offline_head].segment_id != segment_id) {
		return false;
	}

	app->offline_ring[app->offline_head].occupied = false;
	app->offline_head = (app->offline_head + 1U) % BB_OFFLINE_RING_CAPACITY;
	app->offline_count--;
	return true;
}

bool bb_app_console_command(bb_zephyr_app_t *app, bool unlocked, const char *cmd,
			    uint64_t now_ms, char *out, size_t out_len)
{
	uint8_t count;

	if (app == NULL || !unlocked || cmd == NULL || out == NULL || out_len == 0U) {
		return false;
	}

	(void)expire_approval_if_needed(app, now_ms);
	count = normalize_bot_count(app->bot_count);
	app->bot_count = count;

	if (strcmp(cmd, "botbod status") == 0) {
		(void)snprintk(out, out_len, "botbod: mode=%u bot=%u/%u offline=%u reset=%u",
			       (unsigned int)app->mode,
			       (unsigned int)app->active_bot,
			       (unsigned int)count,
			       (unsigned int)app->offline_count,
			       app->reset_hold_allowed ? 1U : 0U);
		out[out_len - 1U] = '\0';
		return true;
	}

	if (strcmp(cmd, "botbod bot next") == 0) {
		app->active_bot = (uint8_t)((app->active_bot + 1U) % count);
		(void)snprintk(out, out_len, "botbod: bot=%u", (unsigned int)app->active_bot);
		out[out_len - 1U] = '\0';
		return true;
	}

	if (strcmp(cmd, "botbod bot prev") == 0) {
		app->active_bot = (uint8_t)((app->active_bot + count - 1U) % count);
		(void)snprintk(out, out_len, "botbod: bot=%u", (unsigned int)app->active_bot);
		out[out_len - 1U] = '\0';
		return true;
	}

	if (strcmp(cmd, "botbod approve") == 0) {
		if (app->mode != BB_APP_MODE_APPROVAL_PENDING) {
			(void)snprintk(out, out_len, "botbod: no_pending_approval");
			out[out_len - 1U] = '\0';
			return true;
		}
		app->last_decision = BB_APPROVAL_APPROVED;
		app->mode = BB_APP_MODE_IDLE;
		app->pending_approval_id[0] = '\0';
		app->approval_deadline_ms = 0U;
		emit_gesture(app, BBP_BLE_GESTURE_APPROVAL_APPROVE);
		(void)snprintk(out, out_len, "botbod: approved");
		out[out_len - 1U] = '\0';
		return true;
	}

	if (strcmp(cmd, "botbod deny") == 0) {
		if (app->mode != BB_APP_MODE_APPROVAL_PENDING) {
			(void)snprintk(out, out_len, "botbod: no_pending_approval");
			out[out_len - 1U] = '\0';
			return true;
		}
		app->last_decision = BB_APPROVAL_DENIED;
		app->mode = BB_APP_MODE_IDLE;
		app->pending_approval_id[0] = '\0';
		app->approval_deadline_ms = 0U;
		emit_gesture(app, BBP_BLE_GESTURE_APPROVAL_DENY);
		(void)snprintk(out, out_len, "botbod: denied");
		out[out_len - 1U] = '\0';
		return true;
	}

	if (strcmp(cmd, "botbod offline count") == 0) {
		(void)snprintk(out, out_len, "botbod: offline=%u overflow=%u",
			       (unsigned int)app->offline_count,
			       (unsigned int)app->offline_overflow_count);
		out[out_len - 1U] = '\0';
		return true;
	}

	(void)k_bb_console_words;
	return false;
}

static void emit_offline_segment_fetch(bb_zephyr_app_t *app, const bb_offline_segment_meta_t *seg)
{
	uint8_t ctrl_buf[BBP_BLE_MAX_FRAME_LEN];
	size_t ctrl_len = 0U;
	bbp_ble_queue_ack_t meta_ack;
	size_t max_chunk = calc_max_audio_chunk_bytes(app);
	size_t offset = 0U;
	uint16_t seq = 0U;

	memset(&meta_ack, 0, sizeof(meta_ack));
	meta_ack.op = BBP_BLE_QUEUE_OP_SEGMENT_META;
	meta_ack.segment_id = seg->segment_id;
	meta_ack.has_segment_info = true;
	meta_ack.segment_info.segment_id = seg->segment_id;
	meta_ack.segment_info.codec = 0x02U; /* LC3 */
	meta_ack.segment_info.sample_rate_hz = 16000U;
	meta_ack.segment_info.channels = 1U;
	meta_ack.segment_info.frame_bytes = 40U;
	meta_ack.segment_info.frame_duration_us = 10000U;
	meta_ack.segment_info.total_bytes = seg->stored_bytes > 0U ? seg->stored_bytes : seg->total_bytes;
	meta_ack.segment_info.start_unix_ms = seg->recorded_at_ms;

	if (bbp_ble_encode_queue_ack(&meta_ack, 0U, ctrl_buf, sizeof(ctrl_buf), &ctrl_len) ==
	    BBP_BLE_OK) {
		emit_control_frame(app, ctrl_buf, ctrl_len);
	}

	if (seg->stored_bytes == 0U) {
		uint8_t empty_buf[BBP_BLE_MAX_FRAME_LEN];
		size_t empty_len = 0U;

		if (bbp_ble_encode_audio_chunk(0U, NULL, 0U,
					       BBP_BLE_FLAG_OFFLINE_REPLAY | BBP_BLE_FLAG_END_OF_STREAM,
					       empty_buf, sizeof(empty_buf), &empty_len) ==
		    BBP_BLE_OK) {
			emit_data_frame(app, empty_buf, empty_len);
		}
		return;
	}

	while (offset < (size_t)seg->stored_bytes) {
		uint8_t data_buf[BBP_BLE_MAX_FRAME_LEN];
		size_t data_len = 0U;
		size_t remain = (size_t)seg->stored_bytes - offset;
		size_t piece = remain < max_chunk ? remain : max_chunk;
		uint8_t flags = BBP_BLE_FLAG_OFFLINE_REPLAY;

		if (offset + piece >= (size_t)seg->stored_bytes) {
			flags |= BBP_BLE_FLAG_END_OF_STREAM;
		}
		if (bbp_ble_encode_audio_chunk(seq, seg->data + offset, piece, flags,
					       data_buf, sizeof(data_buf), &data_len) ==
		    BBP_BLE_OK) {
			emit_data_frame(app, data_buf, data_len);
		}
		offset += piece;
		seq++;
	}
}

void bb_app_gatt_on_connect(bb_zephyr_app_t *app)
{
	if (app == NULL) {
		return;
	}
	app->ble_connected = true;
	/* 每次重新建连强制归零连接级认证与会话密封状态 */
	app->ble_authenticated = false;
	app->auth_challenge_pending = false;
	bbp_ble_secure_zero(app->pending_challenge, sizeof(app->pending_challenge));
	bbp_ble_secure_zero(app->pending_dev_rnd, sizeof(app->pending_dev_rnd));
	bbp_ble_sealer_reset(&app->sealer);
}

void bb_app_gatt_on_disconnect(bb_zephyr_app_t *app)
{
	if (app == NULL) {
		return;
	}
	app->ble_connected = false;
	app->ble_authenticated = false;
	app->auth_challenge_pending = false;
	bbp_ble_secure_zero(app->pending_challenge, sizeof(app->pending_challenge));
	bbp_ble_secure_zero(app->pending_dev_rnd, sizeof(app->pending_dev_rnd));
	bbp_ble_sealer_reset(&app->sealer);
	if (app->mode == BB_APP_MODE_RECORDING) {
		app->mode = BB_APP_MODE_IDLE;
		app->active_audio_seq = 0U;
		app->active_recording_bytes = 0U;
		app->active_recording_frames = 0U;
		app->active_recording_stored = 0U;
	}
}

void bb_app_gatt_set_authenticated(bb_zephyr_app_t *app, bool authenticated)
{
	if (app == NULL) {
		return;
	}
	if (app->recovery_mode) {
		app->ble_authenticated = false;
		bbp_ble_sealer_reset(&app->sealer);
		return;
	}
	app->ble_authenticated = app->ble_connected && authenticated;
	if (!app->ble_authenticated) {
		bbp_ble_sealer_reset(&app->sealer);
	}
}

bbp_ble_rc_t bb_app_gatt_on_control_rx(bb_zephyr_app_t *app, const uint8_t *raw,
				       size_t raw_len, uint64_t now_ms)
{
	bbp_ble_frame_t frame;
	uint8_t decrypted_frame[BBP_BLE_MAX_FRAME_LEN];
	size_t decrypted_len = 0U;
	bool was_encrypted = false;
	bbp_ble_rc_t rc;

	if (app == NULL || raw == NULL) {
		return BBP_BLE_ERR_NULL;
	}

	rc = bbp_ble_decode_frame(raw, raw_len, &frame);
	if (rc != BBP_BLE_OK) {
		emit_error(app, 0U, (uint16_t)BBP_BLE_PROTO_ERR_INVALID_VALUE, "bad frame");
		return rc;
	}

	if ((frame.flags & BBP_BLE_FLAG_ENCRYPTED) != 0U) {
		if (!app->ble_authenticated || !app->sealer.initialized) {
			emit_error_opts(app, (uint8_t)frame.frame_type,
					(uint16_t)BBP_BLE_PROTO_ERR_AUTH_REQUIRED,
					"encrypted before auth", true);
			return BBP_BLE_ERR_AUTH_FAIL;
		}
		rc = bbp_ble_sealer_unseal_frame(&app->sealer, raw, raw_len,
						 decrypted_frame, sizeof(decrypted_frame),
						 &decrypted_len);
		if (rc != BBP_BLE_OK) {
			emit_error(app, (uint8_t)frame.frame_type,
				   (uint16_t)BBP_BLE_PROTO_ERR_INSECURE, "seal verify failed");
			return rc;
		}
		rc = bbp_ble_decode_frame(decrypted_frame, decrypted_len, &frame);
		if (rc != BBP_BLE_OK) {
			emit_error(app, 0U, (uint16_t)BBP_BLE_PROTO_ERR_INVALID_VALUE,
				   "bad decrypted frame");
			return rc;
		}
		was_encrypted = true;
	} else if (app->ble_authenticated && app->sealer.initialized &&
		   frame.frame_type != BBP_BLE_FRAME_PING &&
		   frame.frame_type != BBP_BLE_FRAME_AUTH_CHALLENGE &&
		   frame.frame_type != BBP_BLE_FRAME_AUTH_PROOF) {
		/* 已激活加密会话时严禁明文业务指令绕过 */
		emit_error(app, (uint8_t)frame.frame_type,
			   (uint16_t)BBP_BLE_PROTO_ERR_INSECURE, "sealed session required");
		return BBP_BLE_ERR_AUTH_FAIL;
	}

	if (frame.frame_type == BBP_BLE_FRAME_PING) {
		emit_status_opts(app, !was_encrypted);
		return BBP_BLE_OK;
	}

	if (app->recovery_mode) {
		emit_error_opts(app, (uint8_t)frame.frame_type,
				(uint16_t)BBP_BLE_PROTO_ERR_RECOVERY_MODE,
				"recovery active", true);
		return BBP_BLE_OK;
	}

	if (frame.frame_type == BBP_BLE_FRAME_AUTH_CHALLENGE) {
		bbp_ble_auth_challenge_t ch;
		uint8_t secret_buf[BBP_BLE_AUTH_PSK_LEN];
		uint8_t auth_k[BBP_BLE_AUTH_KEY_LEN];
		bbp_ble_auth_proof_t resp;
		uint8_t out_buf[BBP_BLE_MAX_FRAME_LEN];
		size_t out_len = 0U;

		rc = bbp_ble_decode_auth_challenge(&frame, &ch);
		if (rc != BBP_BLE_OK) {
			emit_error_opts(app, (uint8_t)frame.frame_type,
					(uint16_t)BBP_BLE_PROTO_ERR_INVALID_VALUE,
					"bad auth challenge", true);
			return rc;
		}
		app->ble_authenticated = false;
		app->auth_challenge_pending = false;
		bbp_ble_sealer_reset(&app->sealer);

		if (app->gatt_cb.read_device_secret == NULL ||
		    !app->gatt_cb.read_device_secret(app->gatt_cb.user_data, secret_buf)) {
			bbp_ble_secure_zero(secret_buf, sizeof(secret_buf));
			emit_error_opts(app, (uint8_t)frame.frame_type,
					(uint16_t)BBP_BLE_PROTO_ERR_NOT_PROVISIONED,
					"secret not provisioned", true);
			return BBP_BLE_OK;
		}
		if (app->gatt_cb.fill_random == NULL ||
		    !app->gatt_cb.fill_random(app->gatt_cb.user_data, app->pending_dev_rnd,
					      sizeof(app->pending_dev_rnd))) {
			bbp_ble_secure_zero(secret_buf, sizeof(secret_buf));
			emit_error_opts(app, (uint8_t)frame.frame_type,
					(uint16_t)BBP_BLE_PROTO_ERR_BUSY,
					"rng unavailable", true);
			return BBP_BLE_OK;
		}

		memcpy(app->pending_challenge, ch.challenge, sizeof(app->pending_challenge));
		memset(&resp, 0, sizeof(resp));
		memcpy(resp.nonce, app->pending_dev_rnd, sizeof(resp.nonce));
		resp.is_companion_confirm = false;

		rc = bbp_ble_derive_auth_key(secret_buf, auth_k);
		if (rc == BBP_BLE_OK) {
			rc = bbp_ble_compute_auth_proof(auth_k, app->pending_challenge,
							app->device_id, app->pending_dev_rnd,
							resp.proof);
		}
		bbp_ble_secure_zero(secret_buf, sizeof(secret_buf));
		bbp_ble_secure_zero(auth_k, sizeof(auth_k));

		if (rc != BBP_BLE_OK) {
			emit_error_opts(app, (uint8_t)frame.frame_type,
					(uint16_t)BBP_BLE_PROTO_ERR_INVALID_VALUE,
					"auth compute failed", true);
			return rc;
		}
		app->auth_challenge_pending = true;
		if (bbp_ble_encode_auth_proof(&resp, 0U, out_buf, sizeof(out_buf), &out_len) ==
		    BBP_BLE_OK) {
			emit_control_frame_raw(app, out_buf, out_len, true);
		}
		return BBP_BLE_OK;
	}

	if (frame.frame_type == BBP_BLE_FRAME_AUTH_PROOF) {
		bbp_ble_auth_proof_t got;
		uint8_t secret_buf[BBP_BLE_AUTH_PSK_LEN];
		uint8_t auth_k[BBP_BLE_AUTH_KEY_LEN];
		uint8_t want_proof[BBP_BLE_AUTH_PROOF_LEN];
		bool matched = false;

		rc = bbp_ble_decode_auth_proof(&frame, &got);
		if (rc != BBP_BLE_OK || !got.is_companion_confirm || !app->auth_challenge_pending) {
			emit_error_opts(app, (uint8_t)frame.frame_type,
					(uint16_t)BBP_BLE_PROTO_ERR_INVALID_VALUE,
					"invalid auth confirm", true);
			return BBP_BLE_ERR_BAD_PAYLOAD;
		}
		if (app->gatt_cb.read_device_secret == NULL ||
		    !app->gatt_cb.read_device_secret(app->gatt_cb.user_data, secret_buf)) {
			bbp_ble_secure_zero(secret_buf, sizeof(secret_buf));
			emit_error_opts(app, (uint8_t)frame.frame_type,
					(uint16_t)BBP_BLE_PROTO_ERR_NOT_PROVISIONED,
					"secret not provisioned", true);
			return BBP_BLE_OK;
		}

		rc = bbp_ble_derive_auth_key(secret_buf, auth_k);
		if (rc == BBP_BLE_OK) {
			rc = bbp_ble_compute_companion_confirm_proof(
				auth_k, app->pending_challenge, app->device_id,
				app->pending_dev_rnd, got.nonce, want_proof);
		}
		if (rc == BBP_BLE_OK) {
			matched = bbp_ble_ct_equal(want_proof, got.proof, sizeof(want_proof));
		}
		bbp_ble_secure_zero(auth_k, sizeof(auth_k));
		bbp_ble_secure_zero(want_proof, sizeof(want_proof));

		if (!matched) {
			bbp_ble_secure_zero(secret_buf, sizeof(secret_buf));
			app->ble_authenticated = false;
			app->auth_challenge_pending = false;
			bbp_ble_sealer_reset(&app->sealer);
			emit_error_opts(app, (uint8_t)frame.frame_type,
					(uint16_t)BBP_BLE_PROTO_ERR_AUTH_REJECTED,
					"companion confirm mismatch", true);
			return BBP_BLE_ERR_AUTH_FAIL;
		}

		rc = bbp_ble_sealer_init(&app->sealer, secret_buf, app->device_id,
					 app->pending_challenge, app->pending_dev_rnd, got.nonce,
					 BBP_BLE_SEAL_DIR_PENDANT_TO_COMPANION,
					 BBP_BLE_SEAL_DIR_COMPANION_TO_PENDANT);
		bbp_ble_secure_zero(secret_buf, sizeof(secret_buf));
		app->auth_challenge_pending = false;
		bbp_ble_secure_zero(app->pending_challenge, sizeof(app->pending_challenge));
		bbp_ble_secure_zero(app->pending_dev_rnd, sizeof(app->pending_dev_rnd));

		if (rc != BBP_BLE_OK) {
			app->ble_authenticated = false;
			emit_error_opts(app, (uint8_t)frame.frame_type,
					(uint16_t)BBP_BLE_PROTO_ERR_INSECURE,
					"sealer init failed", true);
			return rc;
		}
		app->ble_authenticated = true;
		/* 握手尾帧解锁状态明文发出，之后全量走 bb-ble-seal-v1 加密通道 */
		emit_status_opts(app, true);
		return BBP_BLE_OK;
	}

	if (frame.frame_type == BBP_BLE_FRAME_APPROVAL_PROMPT) {
		bbp_ble_approval_prompt_t prompt;

		if (!app->ble_authenticated) {
			emit_error(app, (uint8_t)frame.frame_type,
				   (uint16_t)BBP_BLE_PROTO_ERR_AUTH_REQUIRED, "auth required");
			return BBP_BLE_OK;
		}
		rc = bbp_ble_decode_approval_prompt(&frame, &prompt);
		if (rc != BBP_BLE_OK) {
			emit_error(app, (uint8_t)frame.frame_type,
				   (uint16_t)BBP_BLE_PROTO_ERR_INVALID_VALUE, "bad prompt");
			return rc;
		}
		(void)bb_app_enter_approval(app, prompt.approval_id, prompt.ttl_seconds, now_ms);
		emit_status(app);
		return BBP_BLE_OK;
	}

	if (frame.frame_type == BBP_BLE_FRAME_QUEUE_ACK) {
		bbp_ble_queue_ack_t ack;

		rc = bbp_ble_decode_queue_ack(&frame, &ack);
		if (rc != BBP_BLE_OK) {
			emit_error(app, (uint8_t)frame.frame_type,
				   (uint16_t)BBP_BLE_PROTO_ERR_INVALID_VALUE, "bad queue ack");
			return rc;
		}
		if (ack.op == BBP_BLE_QUEUE_OP_QUERY_STATUS) {
			emit_status(app);
			return BBP_BLE_OK;
		}
		if (!app->ble_authenticated) {
			emit_error(app, (uint8_t)frame.frame_type,
				   (uint16_t)BBP_BLE_PROTO_ERR_AUTH_REQUIRED, "auth required");
			return BBP_BLE_OK;
		}
		if (ack.op == BBP_BLE_QUEUE_OP_FETCH_SEGMENT) {
			const bb_offline_segment_meta_t *seg = NULL;

			if (app->offline_count == 0U) {
				emit_error(app, (uint8_t)frame.frame_type,
					   (uint16_t)BBP_BLE_PROTO_ERR_INVALID_VALUE,
					   "no offline segments");
				return BBP_BLE_OK;
			}
			if (ack.segment_id == BB_QUEUE_ACK_CLEAR_ALL || ack.segment_id == 0U) {
				seg = bb_app_offline_peek_oldest(app);
			} else if (ack.segment_id < app->offline_count) {
				size_t idx = (app->offline_head + ack.segment_id) %
					     BB_OFFLINE_RING_CAPACITY;
				if (app->offline_ring[idx].occupied) {
					seg = &app->offline_ring[idx];
				}
			}
			if (seg == NULL) {
				emit_error(app, (uint8_t)frame.frame_type,
					   (uint16_t)BBP_BLE_PROTO_ERR_INVALID_VALUE,
					   "segment not found");
				return BBP_BLE_ERR_BAD_PAYLOAD;
			}
			emit_offline_segment_fetch(app, seg);
			return BBP_BLE_OK;
		}
		if (ack.op == BBP_BLE_QUEUE_OP_ACK_CLEAR) {
			if (!bb_app_offline_ack_segment(app, ack.segment_id)) {
				emit_error(app, (uint8_t)frame.frame_type,
					   (uint16_t)BBP_BLE_PROTO_ERR_INVALID_VALUE,
					   "segment mismatch");
				return BBP_BLE_ERR_BAD_PAYLOAD;
			}
			emit_status(app);
			return BBP_BLE_OK;
		}
		emit_status(app);
		return BBP_BLE_OK;
	}

	if (frame.frame_type == BBP_BLE_FRAME_BOT_SWITCH) {
		bbp_ble_bot_switch_t sw;
		uint8_t count;

		if (!app->ble_authenticated) {
			emit_error(app, (uint8_t)frame.frame_type,
				   (uint16_t)BBP_BLE_PROTO_ERR_AUTH_REQUIRED, "auth required");
			return BBP_BLE_OK;
		}
		rc = bbp_ble_decode_bot_switch(&frame, &sw);
		if (rc != BBP_BLE_OK) {
			emit_error(app, (uint8_t)frame.frame_type,
				   (uint16_t)BBP_BLE_PROTO_ERR_INVALID_VALUE, "bad bot switch");
			return rc;
		}
		count = normalize_bot_count(app->bot_count);
		app->bot_count = count;
		if (sw.action == BBP_BLE_BOT_ACTION_NEXT) {
			app->active_bot = (uint8_t)((app->active_bot + 1U) % count);
		} else if (sw.action == BBP_BLE_BOT_ACTION_PREV) {
			app->active_bot = (uint8_t)((app->active_bot + count - 1U) % count);
		} else if (sw.action == BBP_BLE_BOT_ACTION_REQUEST) {
			app->active_bot = (uint8_t)(sw.bot_index % count);
		}
		emit_bot_switch_result(app, BBP_BLE_BOT_ACTION_RESULT_OK, sw.bot_id);
		return BBP_BLE_OK;
	}

	emit_error(app, (uint8_t)frame.frame_type,
		   (uint16_t)BBP_BLE_PROTO_ERR_UNSUPPORTED, "unsupported frame");
	return BBP_BLE_OK;
}
