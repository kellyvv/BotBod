/*
 * Copyright (c) 2026 BotBod Contributors
 *
 * SPDX-License-Identifier: Apache-2.0
 */

#include <assert.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "botbod_ble_proto.h"
#include "botbod_zephyr_app.h"

/* 轻量 GATT 通知捕获桩 */
#define MAX_CAPTURED_FRAMES 32U

typedef struct {
	uint8_t ctrl_frames[MAX_CAPTURED_FRAMES][BBP_BLE_MAX_FRAME_LEN];
	size_t ctrl_lens[MAX_CAPTURED_FRAMES];
	size_t ctrl_count;

	uint8_t data_frames[MAX_CAPTURED_FRAMES][BBP_BLE_MAX_FRAME_LEN];
	size_t data_lens[MAX_CAPTURED_FRAMES];
	size_t data_count;
} test_gatt_sink_t;

static int sink_notify_control(void *user_data, const uint8_t *frame, size_t len)
{
	test_gatt_sink_t *sink = (test_gatt_sink_t *)user_data;

	if (sink->ctrl_count < MAX_CAPTURED_FRAMES && len <= BBP_BLE_MAX_FRAME_LEN) {
		memcpy(sink->ctrl_frames[sink->ctrl_count], frame, len);
		sink->ctrl_lens[sink->ctrl_count] = len;
		sink->ctrl_count++;
	}
	return 0;
}

static int sink_notify_data(void *user_data, const uint8_t *frame, size_t len)
{
	test_gatt_sink_t *sink = (test_gatt_sink_t *)user_data;

	if (sink->data_count < MAX_CAPTURED_FRAMES && len <= BBP_BLE_MAX_FRAME_LEN) {
		memcpy(sink->data_frames[sink->data_count], frame, len);
		sink->data_lens[sink->data_count] = len;
		sink->data_count++;
	}
	return 0;
}

static int hex_nibble(char ch)
{
	if (ch >= '0' && ch <= '9') {
		return ch - '0';
	}
	if (ch >= 'a' && ch <= 'f') {
		return 10 + (ch - 'a');
	}
	if (ch >= 'A' && ch <= 'F') {
		return 10 + (ch - 'A');
	}
	return -1;
}

static bool parse_hex_bytes(const char *hex, uint8_t *out, size_t out_cap, size_t *out_len)
{
	size_t slen = strlen(hex);
	size_t i;

	if ((slen % 2U) != 0U || (slen / 2U) > out_cap) {
		return false;
	}
	for (i = 0U; i < slen; i += 2U) {
		int hi = hex_nibble(hex[i]);
		int lo = hex_nibble(hex[i + 1U]);

		if (hi < 0 || lo < 0) {
			return false;
		}
		out[i / 2U] = (uint8_t)((hi << 4) | lo);
	}
	*out_len = slen / 2U;
	return true;
}

/* 跨语言测试向量 CLI 桥接：解码给定十六进制帧并输出 JSON 供 Python 逐字节对拍 */
static int cli_decode_hex_vector(const char *hex_str)
{
	uint8_t raw[BBP_BLE_MAX_FRAME_LEN + 16U];
	uint8_t reencoded[BBP_BLE_MAX_FRAME_LEN];
	size_t raw_len = 0U;
	size_t reenc_len = 0U;
	bbp_ble_frame_t frame;
	bbp_ble_rc_t rc;
	size_t i;

	if (!parse_hex_bytes(hex_str, raw, sizeof(raw), &raw_len)) {
		return 2;
	}
	rc = bbp_ble_decode_frame(raw, raw_len, &frame);
	if (rc != BBP_BLE_OK) {
		printf("{\"ok\":false,\"rc\":%d}\n", (int)rc);
		return 1;
	}

	/* 验证重新编码与原始字节完全一致 */
	rc = bbp_ble_encode_frame(frame.frame_type, frame.flags, frame.payload, frame.payload_len,
				  reencoded, sizeof(reencoded), &reenc_len);
	if (rc != BBP_BLE_OK || reenc_len != raw_len || memcmp(raw, reencoded, raw_len) != 0) {
		printf("{\"ok\":false,\"rc\":-100}\n");
		return 3;
	}

	printf("{\"ok\":true,\"magic\":\"BB\",\"version\":%u,\"frame_type\":\"%s\","
	       "\"flags\":{\"end_of_stream\":%s,\"encrypted\":%s,\"offline_replay\":%s,"
	       "\"reserved_bits\":%u},\"payload_len\":%u,\"reencoded_hex\":\"",
	       (unsigned int)frame.version,
	       bbp_ble_frame_type_name(frame.frame_type),
	       (frame.flags & BBP_BLE_FLAG_END_OF_STREAM) ? "true" : "false",
	       (frame.flags & BBP_BLE_FLAG_ENCRYPTED) ? "true" : "false",
	       (frame.flags & BBP_BLE_FLAG_OFFLINE_REPLAY) ? "true" : "false",
	       (unsigned int)(frame.flags & BBP_BLE_FLAG_RESERVED_MASK),
	       (unsigned int)frame.payload_len);
	for (i = 0U; i < reenc_len; i++) {
		printf("%02x", (unsigned int)reencoded[i]);
	}
	printf("\"");

	if (frame.frame_type == BBP_BLE_FRAME_GESTURE) {
		bbp_ble_gesture_payload_t gp;

		if (bbp_ble_decode_gesture(&frame, &gp) != BBP_BLE_OK) {
			return 4;
		}
		printf(",\"gesture\":\"%s\"", bbp_ble_gesture_name(gp.gesture));
	} else if (frame.frame_type == BBP_BLE_FRAME_AUDIO_CHUNK) {
		bbp_ble_audio_chunk_t chunk;

		if (bbp_ble_decode_audio_chunk(&frame, &chunk) != BBP_BLE_OK) {
			return 5;
		}
		printf(",\"seq\":%u", (unsigned int)chunk.seq);
	}

	printf("}\n");
	return 0;
}

/* 编译期强绑定函数指针类型，阻断头文件原型漂移 */
static void verify_prototype_bindings(void)
{
	bbp_ble_rc_t (*fn_enc)(bbp_ble_frame_type_t, uint8_t, const uint8_t *, size_t,
			       uint8_t *, size_t, size_t *) = &bbp_ble_encode_frame;
	bbp_ble_rc_t (*fn_dec)(const uint8_t *, size_t, bbp_ble_frame_t *) = &bbp_ble_decode_frame;
	bool (*fn_take)(bb_zephyr_app_t *, bool, bool, uint64_t) = &bb_app_press_take;
	bool (*fn_console)(bb_zephyr_app_t *, bool, const char *, uint64_t, char *, size_t) =
		&bb_app_console_command;
	bool (*fn_reset)(const bb_zephyr_app_t *) = &bb_app_reset_hold_allowed;

	assert(fn_enc != NULL);
	assert(fn_dec != NULL);
	assert(fn_take != NULL);
	assert(fn_console != NULL);
	assert(fn_reset != NULL);
}

static void test_ble_proto_codec_and_vectors(void)
{
	uint8_t buf[BBP_BLE_MAX_FRAME_LEN];
	size_t out_len = 0U;
	bbp_ble_frame_t frame;

	/* 1. 精确对齐 bbp_ble_frames.json 中的 gesture_approval_approve 向量 */
	const uint8_t want_gesture[] = { 0x42U, 0x42U, 0x15U, 0x00U, 0x05U };
	bbp_ble_gesture_payload_t gp;

	assert(bbp_ble_encode_gesture(BBP_BLE_GESTURE_APPROVAL_APPROVE, false, 0U, 0U,
				      buf, sizeof(buf), &out_len) == BBP_BLE_OK);
	assert(out_len == sizeof(want_gesture));
	assert(memcmp(buf, want_gesture, sizeof(want_gesture)) == 0);
	assert(bbp_ble_decode_frame(buf, out_len, &frame) == BBP_BLE_OK);
	assert(bbp_ble_decode_gesture(&frame, &gp) == BBP_BLE_OK);
	assert(gp.gesture == BBP_BLE_GESTURE_APPROVAL_APPROVE);
	assert(strcmp(bbp_ble_gesture_name(gp.gesture), "approval_approve") == 0);

	/* 2. 精确对齐 audio_chunk_offline_eos 向量 */
	const uint8_t audio_bytes[] = { 0xAAU, 0xBBU, 0xCCU, 0xDDU };
	const uint8_t want_audio[] = {
		0x42U, 0x42U, 0x17U, 0x05U, 0x00U, 0x03U, 0xAAU, 0xBBU, 0xCCU, 0xDDU
	};
	bbp_ble_audio_chunk_t chunk;

	assert(bbp_ble_encode_audio_chunk(3U, audio_bytes, sizeof(audio_bytes),
					  BBP_BLE_FLAG_END_OF_STREAM | BBP_BLE_FLAG_OFFLINE_REPLAY,
					  buf, sizeof(buf), &out_len) == BBP_BLE_OK);
	assert(out_len == sizeof(want_audio));
	assert(memcmp(buf, want_audio, sizeof(want_audio)) == 0);
	assert(bbp_ble_decode_frame(buf, out_len, &frame) == BBP_BLE_OK);
	assert(bbp_ble_decode_audio_chunk(&frame, &chunk) == BBP_BLE_OK);
	assert(chunk.seq == 3U);
	assert(chunk.audio_len == 4U);
	assert(memcmp(chunk.audio_data, audio_bytes, 4U) == 0);

	/* 3. 负向非法帧拦截 */
	const uint8_t bad_magic[] = { 0x58U, 0x58U, 0x15U, 0x00U, 0x05U };
	const uint8_t bad_ver[] = { 0x42U, 0x42U, 0x25U, 0x00U, 0x05U };
	const uint8_t bad_flags[] = { 0x42U, 0x42U, 0x15U, 0x08U, 0x05U };
	const uint8_t bad_type[] = { 0x42U, 0x42U, 0x1FU, 0x00U };

	assert(bbp_ble_decode_frame(bad_magic, sizeof(bad_magic), &frame) == BBP_BLE_ERR_BAD_MAGIC);
	assert(bbp_ble_decode_frame(bad_ver, sizeof(bad_ver), &frame) == BBP_BLE_ERR_BAD_VERSION);
	assert(bbp_ble_decode_frame(bad_flags, sizeof(bad_flags), &frame) ==
	       BBP_BLE_ERR_RESERVED_FLAGS);
	assert(bbp_ble_decode_frame(bad_type, sizeof(bad_type), &frame) == BBP_BLE_ERR_BAD_TYPE);

	/* 4. 校验状态、审批提示、队列确认、切 Bot 与错误帧编解码闭环 */
	bbp_ble_status_t st_in = {
		.battery_pct = 88U,
		.fw_major = 1U,
		.fw_minor = 0U,
		.fw_patch = 0U,
		.offline_segments = 5U,
		.mode = (uint8_t)BB_APP_MODE_IDLE,
		.error_code = 0U,
		.active_bot = 2U,
		.status_flags = BBP_BLE_STATUS_FLAG_AUTHENTICATED,
	};
	bbp_ble_status_t st_out;

	assert(bbp_ble_encode_status(&st_in, 0U, buf, sizeof(buf), &out_len) == BBP_BLE_OK);
	assert(bbp_ble_decode_frame(buf, out_len, &frame) == BBP_BLE_OK);
	assert(bbp_ble_decode_status(&frame, &st_out) == BBP_BLE_OK);
	assert(st_out.battery_pct == 88U && st_out.offline_segments == 5U &&
	       st_out.active_bot == 2U);

	bbp_ble_approval_prompt_t pr_in;
	bbp_ble_approval_prompt_t pr_out;

	memset(&pr_in, 0, sizeof(pr_in));
	snprintf(pr_in.approval_id, sizeof(pr_in.approval_id), "appr-001");
	snprintf(pr_in.summary, sizeof(pr_in.summary), "confirm send");
	pr_in.ttl_seconds = 30U;
	pr_in.risk_level = 2U;
	assert(bbp_ble_encode_approval_prompt(&pr_in, 0U, buf, sizeof(buf), &out_len) ==
	       BBP_BLE_OK);
	assert(bbp_ble_decode_frame(buf, out_len, &frame) == BBP_BLE_OK);
	assert(bbp_ble_decode_approval_prompt(&frame, &pr_out) == BBP_BLE_OK);
	assert(strcmp(pr_out.approval_id, "appr-001") == 0);
	assert(pr_out.ttl_seconds == 30U);
}

static void test_approval_timeout_and_press_shield(void)
{
	bb_zephyr_app_t app;
	test_gatt_sink_t sink;
	bb_app_gatt_callbacks_t cb = {
		.user_data = &sink,
		.notify_control = sink_notify_control,
		.notify_data = sink_notify_data,
		.notify_console = NULL,
	};

	memset(&sink, 0, sizeof(sink));
	bb_app_init(&app, &cb);
	bb_app_gatt_on_connect(&app);
	bb_app_gatt_set_authenticated(&app, true);

	/* 1. 发布态非真实中断按键必须无条件屏蔽 */
	assert(bb_app_enter_approval(&app, "appr-shield", 30U, 1000U) == true);
	assert(bb_app_press_take(&app, false, false, 2000U) == false);
	assert(app.mode == BB_APP_MODE_APPROVAL_PENDING);
	assert(app.last_decision == BB_APPROVAL_NONE);

	/* 2. 短按确认审批通过 */
	assert(bb_app_on_button_edge(&app, true, 2000U, true, false) == true);
	/* 抖动毛刺（间隔 10ms < 30ms）必须被软件消抖过滤 */
	assert(bb_app_on_button_edge(&app, false, 2010U, true, false) == false);
	assert(bb_app_on_button_edge(&app, false, 2100U, true, false) == true);
	assert(app.mode == BB_APP_MODE_IDLE);
	assert(app.last_decision == BB_APPROVAL_APPROVED);
	assert(sink.ctrl_count == 1U);
	assert(sink.ctrl_frames[0][4] == (uint8_t)BBP_BLE_GESTURE_APPROVAL_APPROVE);

	/* 3. 长按拒绝审批 */
	assert(bb_app_enter_approval(&app, "appr-deny", 30U, 3000U) == true);
	assert(bb_app_on_button_edge(&app, true, 3100U, true, false) == true);
	bb_app_tick(&app, 4000U); /* 按住 900ms >= 800ms */
	assert(app.mode == BB_APP_MODE_IDLE);
	assert(app.last_decision == BB_APPROVAL_DENIED);
	assert(bb_app_on_button_edge(&app, false, 4100U, true, false) == true);
	assert(app.last_decision == BB_APPROVAL_DENIED);

	/* 4. 审批超时故障闭锁：超时后按短按绝不能放行 */
	assert(bb_app_enter_approval(&app, "appr-timeout", 5U, 10000U) == true);
	bb_app_tick(&app, 15001U);
	assert(app.mode == BB_APP_MODE_IDLE);
	assert(app.last_decision == BB_APPROVAL_TIMED_OUT);
	assert(bb_app_press_take(&app, true, false, 15100U) == false);
	assert(app.last_decision == BB_APPROVAL_TIMED_OUT);
}

static void test_double_press_bot_switch_ptt_and_offline_ring(void)
{
	bb_zephyr_app_t app;
	test_gatt_sink_t sink;
	bb_app_gatt_callbacks_t cb = {
		.user_data = &sink,
		.notify_control = sink_notify_control,
		.notify_data = sink_notify_data,
		.notify_console = NULL,
	};
	const uint8_t pcm_dummy[8] = { 1U, 2U, 3U, 4U, 5U, 6U, 7U, 8U };

	memset(&sink, 0, sizeof(sink));
	bb_app_init(&app, &cb);
	bb_app_set_bot_count(&app, 3U);
	bb_app_gatt_on_connect(&app);
	bb_app_gatt_set_authenticated(&app, true);

	/* 1. 双按切智能体 */
	assert(bb_app_on_button_edge(&app, true, 100U, true, false) == true);
	assert(bb_app_on_button_edge(&app, false, 160U, true, false) == true);
	assert(app.active_bot == 0U);
	assert(bb_app_on_button_edge(&app, true, 250U, true, false) == true);
	assert(bb_app_on_button_edge(&app, false, 310U, true, false) == true);
	assert(app.active_bot == 1U);

	/* 2. 在线长按推键对讲与实时音频分片 + 尾帧 */
	assert(bb_app_on_button_edge(&app, true, 1000U, true, false) == true);
	bb_app_tick(&app, 1850U);
	assert(app.mode == BB_APP_MODE_RECORDING);
	assert(bb_app_record_audio_chunk(&app, pcm_dummy, sizeof(pcm_dummy), 1860U) == true);
	assert(sink.data_count == 1U);
	assert(bb_app_on_button_edge(&app, false, 2000U, true, false) == true);
	assert(app.mode == BB_APP_MODE_IDLE);
	assert(sink.data_count == 2U);
	assert((sink.data_frames[1][3] & BBP_BLE_FLAG_END_OF_STREAM) != 0U);

	/* 3. 断网离线录音自动入环形缓冲与溢流淘汰计数 */
	bb_app_gatt_on_disconnect(&app);
	assert(app.ble_authenticated == false);
	assert(bb_app_on_button_edge(&app, true, 3000U, true, false) == true);
	bb_app_tick(&app, 3900U);
	assert(app.mode == BB_APP_MODE_RECORDING);
	assert(bb_app_record_audio_chunk(&app, pcm_dummy, sizeof(pcm_dummy), 3920U) == true);
	assert(bb_app_on_button_edge(&app, false, 4000U, true, false) == true);
	assert(bb_app_offline_segment_count(&app) == 1U);

	/* 填满并触发环形覆盖 */
	for (uint32_t i = 0U; i < BB_OFFLINE_RING_CAPACITY + 2U; i++) {
		assert(bb_app_offline_enqueue_segment(&app, 120U, 2U, 5000U + i, NULL) == true);
	}
	assert(bb_app_offline_segment_count(&app) == (uint16_t)BB_OFFLINE_RING_CAPACITY);
	assert(app.offline_overflow_count == 3U);

	/* 4. 重连后未认证收到 queue_ack(ACK_CLEAR) 必须拒绝，认证后才可按序号释放 */
	bb_app_gatt_on_connect(&app);
	const bb_offline_segment_meta_t *oldest = bb_app_offline_peek_oldest(&app);
	uint8_t ack_frame[BBP_BLE_MAX_FRAME_LEN];
	size_t ack_len = 0U;
	bbp_ble_queue_ack_t ack = {
		.op = BBP_BLE_QUEUE_OP_ACK_CLEAR,
		.segment_id = oldest->segment_id,
	};

	assert(bbp_ble_encode_queue_ack(&ack, 0U, ack_frame, sizeof(ack_frame), &ack_len) ==
	       BBP_BLE_OK);
	assert(bb_app_gatt_on_control_rx(&app, ack_frame, ack_len, 6000U) == BBP_BLE_OK);
	/* 未认证：队列长度不变，且返回 AUTH_REQUIRED 错误帧 */
	assert(bb_app_offline_segment_count(&app) == (uint16_t)BB_OFFLINE_RING_CAPACITY);

	bb_app_gatt_set_authenticated(&app, true);
	assert(bb_app_gatt_on_control_rx(&app, ack_frame, ack_len, 6100U) == BBP_BLE_OK);
	assert(bb_app_offline_segment_count(&app) == (uint16_t)(BB_OFFLINE_RING_CAPACITY - 1U));
}

static void test_console_whitelist_and_reset_guard(void)
{
	bb_zephyr_app_t app;
	char out[128];
	uint8_t tiny_guard[4] = { 0xAAU, 0x55U, 0xBBU, 0xCCU };

	bb_app_init(&app, NULL);

	/* 安全重置门控默认关闭 */
	assert(bb_app_reset_hold_allowed(&app) == false);
	assert(bb_app_cold_boot_reset_permitted(&app, true) == false);
	bb_app_set_reset_hold_allowed(&app, true);
	assert(bb_app_cold_boot_reset_permitted(&app, true) == true);
	assert(bb_app_cold_boot_reset_permitted(&app, false) == false);

#if defined(CONFIG_BOTBOD_SAFE_HOLD) && (CONFIG_BOTBOD_SAFE_HOLD)
	assert(bb_app_safe_hold_allowed(&app) == true);
#else
	assert(bb_app_safe_hold_allowed(&app) == false);
#endif

	/* 遥测接口校验 */
	assert(bb_app_record_reset_cause(&app, 0x42U) == 0x42U);
	bb_app_set_setup_state(&app, true);
	bb_app_mark_healthy(&app);
	bb_app_feed_wdt(&app);
	bb_app_notify_peer_restart(&app);
	assert(app.healthy && app.setup_complete && app.wdt_feed_count == 1U &&
	       app.peer_restart_count == 1U);

	/* 串口未解锁拒绝，解锁后仅全词匹配 */
	assert(bb_app_console_command(&app, false, "botbod status", 100U, out, sizeof(out)) ==
	       false);
	assert(bb_app_console_command(&app, true, "botbod status", 100U, out, sizeof(out)) ==
	       true);
	assert(strstr(out, "botbod: mode=0 bot=0/4 offline=0 reset=1") != NULL);

	assert(bb_app_console_command(&app, true, "botbod", 100U, out, sizeof(out)) == false);
	assert(bb_app_console_command(&app, true, "botbod status extra", 100U, out, sizeof(out)) ==
	       false);

	/* 空指针与 len=1 极小缓冲零越界 */
	assert(bb_app_console_command(&app, true, NULL, 100U, out, sizeof(out)) == false);
	assert(bb_app_console_command(&app, true, "botbod status", 100U, NULL, sizeof(out)) ==
	       false);
	assert(bb_app_console_command(&app, true, "botbod status", 100U, out, 0U) == false);
	assert(bb_app_console_command(&app, true, "botbod status", 100U,
				      (char *)&tiny_guard[1], 1U) == true);
	assert(tiny_guard[0] == 0xAAU && tiny_guard[1] == 0U &&
	       tiny_guard[2] == 0xBBU && tiny_guard[3] == 0xCCU);
}

typedef struct {
	uint8_t secret[BBP_BLE_AUTH_PSK_LEN];
	uint8_t fixed_rnd[BBP_BLE_AUTH_NONCE_LEN];
	uint8_t ctrl_frames[16][BBP_BLE_MAX_FRAME_LEN];
	size_t ctrl_lens[16];
	size_t ctrl_count;
	uint8_t data_frames[16][BBP_BLE_MAX_FRAME_LEN];
	size_t data_lens[16];
	size_t data_count;
} test_secure_sink_t;

static int secure_sink_ctrl(void *user_data, const uint8_t *frame, size_t len)
{
	test_secure_sink_t *s = (test_secure_sink_t *)user_data;

	if (s->ctrl_count < 16U && len <= BBP_BLE_MAX_FRAME_LEN) {
		memcpy(s->ctrl_frames[s->ctrl_count], frame, len);
		s->ctrl_lens[s->ctrl_count] = len;
		s->ctrl_count++;
	}
	return 0;
}

static int secure_sink_data(void *user_data, const uint8_t *frame, size_t len)
{
	test_secure_sink_t *s = (test_secure_sink_t *)user_data;

	if (s->data_count < 16U && len <= BBP_BLE_MAX_FRAME_LEN) {
		memcpy(s->data_frames[s->data_count], frame, len);
		s->data_lens[s->data_count] = len;
		s->data_count++;
	}
	return 0;
}

static bool secure_sink_read_secret(void *user_data, uint8_t out_secret[BBP_BLE_AUTH_PSK_LEN])
{
	test_secure_sink_t *s = (test_secure_sink_t *)user_data;

	memcpy(out_secret, s->secret, BBP_BLE_AUTH_PSK_LEN);
	return true;
}

static bool secure_sink_fill_rnd(void *user_data, uint8_t *out_buf, size_t len)
{
	test_secure_sink_t *s = (test_secure_sink_t *)user_data;
	size_t i;

	for (i = 0U; i < len; ++i) {
		out_buf[i] = s->fixed_rnd[i % BBP_BLE_AUTH_NONCE_LEN];
	}
	return true;
}

static void test_mutual_auth_encrypted_session_and_offline_replay(void)
{
	bb_zephyr_app_t app;
	test_secure_sink_t sink;
	bb_app_gatt_callbacks_t cbs;
	uint8_t sample_audio[240];
	size_t i;

	memset(&sink, 0, sizeof(sink));
	memset(sink.secret, 0x11, sizeof(sink.secret));
	for (i = 0U; i < BBP_BLE_AUTH_NONCE_LEN; ++i) {
		sink.fixed_rnd[i] = (uint8_t)(0x01U + i);
	}
	for (i = 0U; i < sizeof(sample_audio); ++i) {
		sample_audio[i] = (uint8_t)((i * 7U + 0xA5U) & 0xFFU);
	}

	memset(&cbs, 0, sizeof(cbs));
	cbs.user_data = &sink;
	cbs.notify_control = secure_sink_ctrl;
	cbs.notify_data = secure_sink_data;
	cbs.read_device_secret = secure_sink_read_secret;
	cbs.fill_random = secure_sink_fill_rnd;

	bb_app_init(&app, &cbs);
	bb_app_set_device_id(&app, "bb-pendant-01");

	/* 1. 断连离线录音：真实保存 240 字节音频载荷到离线环形队列 */
	assert(bb_app_on_button_edge(&app, true, 1000U, true, false));
	bb_app_tick(&app, 1900U);
	assert(app.mode == BB_APP_MODE_RECORDING);
	assert(bb_app_record_audio_chunk(&app, sample_audio, 120U, 1920U));
	assert(bb_app_record_audio_chunk(&app, sample_audio + 120U, 120U, 1940U));
	assert(bb_app_on_button_edge(&app, false, 2000U, true, false));
	assert(bb_app_offline_segment_count(&app) == 1U);

	/* 2. 建连并执行完整 bb-ble-auth-v1 双向认证握手 */
	bb_app_gatt_on_connect(&app);
	bbp_ble_auth_challenge_t ch;
	uint8_t tx_buf[BBP_BLE_MAX_FRAME_LEN];
	size_t tx_len = 0U;
	for (i = 0U; i < BBP_BLE_AUTH_CHALLENGE_LEN; ++i) {
		ch.challenge[i] = (uint8_t)(0xA0U + i);
	}
	ch.timestamp_ms = 1796000000000ULL;
	assert(bbp_ble_encode_auth_challenge(&ch, 0U, tx_buf, sizeof(tx_buf), &tx_len) == BBP_BLE_OK);
	assert(bb_app_gatt_on_control_rx(&app, tx_buf, tx_len, 2100U) == BBP_BLE_OK);
	assert(sink.ctrl_count == 1U);

	/* 验证挂件返回的 AUTH_PROOF 证明标签 */
	bbp_ble_frame_t proof_frame;
	bbp_ble_auth_proof_t dev_proof;
	uint8_t auth_k[BBP_BLE_AUTH_KEY_LEN];
	uint8_t want_dev_proof[BBP_BLE_AUTH_PROOF_LEN];
	assert(bbp_ble_decode_frame(sink.ctrl_frames[0], sink.ctrl_lens[0], &proof_frame) == BBP_BLE_OK);
	assert(bbp_ble_decode_auth_proof(&proof_frame, &dev_proof) == BBP_BLE_OK);
	assert(!dev_proof.is_companion_confirm);
	assert(bbp_ble_derive_auth_key(sink.secret, auth_k) == BBP_BLE_OK);
	assert(bbp_ble_compute_auth_proof(auth_k, ch.challenge, "bb-pendant-01",
					  dev_proof.nonce, want_dev_proof) == BBP_BLE_OK);
	assert(bbp_ble_ct_equal(want_dev_proof, dev_proof.proof, sizeof(want_dev_proof)));

	/* 伴侣下发确认证明完成双向解锁 */
	bbp_ble_auth_proof_t comp_confirm;
	memset(&comp_confirm, 0, sizeof(comp_confirm));
	for (i = 0U; i < BBP_BLE_AUTH_NONCE_LEN; ++i) {
		comp_confirm.nonce[i] = (uint8_t)(0x11U + i);
	}
	comp_confirm.is_companion_confirm = true;
	assert(bbp_ble_compute_companion_confirm_proof(auth_k, ch.challenge, "bb-pendant-01",
						       dev_proof.nonce, comp_confirm.nonce,
						       comp_confirm.proof) == BBP_BLE_OK);
	assert(bbp_ble_encode_auth_proof(&comp_confirm, 0U, tx_buf, sizeof(tx_buf), &tx_len) ==
	       BBP_BLE_OK);
	assert(bb_app_gatt_on_control_rx(&app, tx_buf, tx_len, 2120U) == BBP_BLE_OK);
	assert(app.ble_authenticated == true);
	assert(app.sealer.initialized == true);
	assert(sink.ctrl_count == 2U);

	/* 伴侣端构造对等会话密封器 */
	bbp_ble_sealer_t comp_sealer;
	assert(bbp_ble_sealer_init(&comp_sealer, sink.secret, "bb-pendant-01",
				   ch.challenge, dev_proof.nonce, comp_confirm.nonce,
				   BBP_BLE_SEAL_DIR_COMPANION_TO_PENDANT,
				   BBP_BLE_SEAL_DIR_PENDANT_TO_COMPANION) == BBP_BLE_OK);

	/* 3. 认证后直接发未加密明文业务帧必须被拒绝 */
	bbp_ble_queue_ack_t fetch_ack;
	memset(&fetch_ack, 0, sizeof(fetch_ack));
	fetch_ack.op = BBP_BLE_QUEUE_OP_FETCH_SEGMENT;
	fetch_ack.segment_id = 0U;
	assert(bbp_ble_encode_queue_ack(&fetch_ack, 0U, tx_buf, sizeof(tx_buf), &tx_len) == BBP_BLE_OK);
	assert(bb_app_gatt_on_control_rx(&app, tx_buf, tx_len, 2140U) == BBP_BLE_ERR_AUTH_FAIL);
	/* 解密挂件回发的加密 INSECURE 错误帧以同步伴侣 rx_seq */
	uint8_t dec_buf[BBP_BLE_MAX_FRAME_LEN];
	size_t dec_len = 0U;
	assert(bbp_ble_sealer_unseal_frame(&comp_sealer, sink.ctrl_frames[2], sink.ctrl_lens[2],
					   dec_buf, sizeof(dec_buf), &dec_len) == BBP_BLE_OK);

	/* 4. 发送加密 FETCH_SEGMENT，挂件加密回发 SEGMENT_META + 真实 240 字节音频载荷 */
	uint8_t sealed_tx[BBP_BLE_MAX_FRAME_LEN];
	size_t sealed_tx_len = 0U;
	assert(bbp_ble_sealer_seal_raw_frame(&comp_sealer, tx_buf, tx_len,
					     sealed_tx, sizeof(sealed_tx), &sealed_tx_len) ==
	       BBP_BLE_OK);
	assert(bb_app_gatt_on_control_rx(&app, sealed_tx, sealed_tx_len, 2150U) == BBP_BLE_OK);
	assert(sink.ctrl_count == 4U);
	assert(sink.data_count == 2U); /* 180B + 60B */

	/* 验证加密 SEGMENT_META */
	assert(bbp_ble_sealer_unseal_frame(&comp_sealer, sink.ctrl_frames[3], sink.ctrl_lens[3],
					   dec_buf, sizeof(dec_buf), &dec_len) == BBP_BLE_OK);
	bbp_ble_frame_t meta_f;
	bbp_ble_queue_ack_t meta_out;
	assert(bbp_ble_decode_frame(dec_buf, dec_len, &meta_f) == BBP_BLE_OK);
	assert(bbp_ble_decode_queue_ack(&meta_f, &meta_out) == BBP_BLE_OK);
	assert(meta_out.op == BBP_BLE_QUEUE_OP_SEGMENT_META);
	assert(meta_out.segment_info.total_bytes == 240U);

	/* 验证解密重组后的音频字节与原录音 100% 逐字节一致 */
	uint8_t reassembled[240];
	size_t re_pos = 0U;
	for (i = 0U; i < sink.data_count; ++i) {
		bbp_ble_frame_t df;
		bbp_ble_audio_chunk_t chunk;
		assert(bbp_ble_sealer_unseal_frame(&comp_sealer, sink.data_frames[i],
						   sink.data_lens[i], dec_buf, sizeof(dec_buf),
						   &dec_len) == BBP_BLE_OK);
		assert(bbp_ble_decode_frame(dec_buf, dec_len, &df) == BBP_BLE_OK);
		assert((df.flags & BBP_BLE_FLAG_OFFLINE_REPLAY) != 0U);
		assert(bbp_ble_decode_audio_chunk(&df, &chunk) == BBP_BLE_OK);
		assert(chunk.seq == (uint16_t)i);
		memcpy(reassembled + re_pos, chunk.audio_data, chunk.audio_len);
		re_pos += chunk.audio_len;
	}
	assert(re_pos == sizeof(sample_audio));
	assert(memcmp(reassembled, sample_audio, sizeof(sample_audio)) == 0);

	/* 5. 发送加密 ACK_CLEAR 释放离线录音段 */
	bbp_ble_queue_ack_t clr;
	memset(&clr, 0, sizeof(clr));
	clr.op = BBP_BLE_QUEUE_OP_ACK_CLEAR;
	clr.segment_id = meta_out.segment_id;
	assert(bbp_ble_encode_queue_ack(&clr, 0U, tx_buf, sizeof(tx_buf), &tx_len) == BBP_BLE_OK);
	assert(bbp_ble_sealer_seal_raw_frame(&comp_sealer, tx_buf, tx_len,
					     sealed_tx, sizeof(sealed_tx), &sealed_tx_len) ==
	       BBP_BLE_OK);
	assert(bb_app_gatt_on_control_rx(&app, sealed_tx, sealed_tx_len, 2200U) == BBP_BLE_OK);
	assert(bb_app_offline_segment_count(&app) == 0U);

	/* 6. 低 MTU（ATT_MTU=100，最大 ATT 净荷 97B）加密离线回放与实时录音自动分片不超限 */
	bb_app_gatt_on_disconnect(&app);
	assert(bb_app_on_button_edge(&app, true, 3000U, true, false));
	bb_app_tick(&app, 3850U);
	assert(bb_app_record_audio_chunk(&app, sample_audio, 238U, 3900U));
	assert(bb_app_on_button_edge(&app, false, 3950U, true, false));
	assert(bb_app_offline_segment_count(&app) == 1U);

	sink.ctrl_count = 0U;
	sink.data_count = 0U;
	bb_app_gatt_on_connect(&app);
	bb_app_set_att_mtu(&app, 100U);
	assert(bbp_ble_encode_auth_challenge(&ch, 0U, tx_buf, sizeof(tx_buf), &tx_len) == BBP_BLE_OK);
	assert(bb_app_gatt_on_control_rx(&app, tx_buf, tx_len, 4000U) == BBP_BLE_OK);
	assert(bbp_ble_decode_frame(sink.ctrl_frames[0], sink.ctrl_lens[0], &proof_frame) == BBP_BLE_OK);
	assert(bbp_ble_decode_auth_proof(&proof_frame, &dev_proof) == BBP_BLE_OK);
	assert(bbp_ble_compute_companion_confirm_proof(auth_k, ch.challenge, "bb-pendant-01",
						       dev_proof.nonce, comp_confirm.nonce,
						       comp_confirm.proof) == BBP_BLE_OK);
	assert(bbp_ble_encode_auth_proof(&comp_confirm, 0U, tx_buf, sizeof(tx_buf), &tx_len) ==
	       BBP_BLE_OK);
	assert(bb_app_gatt_on_control_rx(&app, tx_buf, tx_len, 4050U) == BBP_BLE_OK);
	assert(bbp_ble_sealer_init(&comp_sealer, sink.secret, "bb-pendant-01",
				   ch.challenge, dev_proof.nonce, comp_confirm.nonce,
				   BBP_BLE_SEAL_DIR_COMPANION_TO_PENDANT,
				   BBP_BLE_SEAL_DIR_PENDANT_TO_COMPANION) == BBP_BLE_OK);

	/* 触发加密拉取离线录音，校验每帧严格 <= 97 字节且完整还原 238B */
	assert(bbp_ble_encode_queue_ack(&fetch_ack, 0U, tx_buf, sizeof(tx_buf), &tx_len) == BBP_BLE_OK);
	assert(bbp_ble_sealer_seal_raw_frame(&comp_sealer, tx_buf, tx_len,
					     sealed_tx, sizeof(sealed_tx), &sealed_tx_len) ==
	       BBP_BLE_OK);
	assert(bb_app_gatt_on_control_rx(&app, sealed_tx, sealed_tx_len, 4100U) == BBP_BLE_OK);
	/* 消耗 SEGMENT_META 控制帧同步 rx_seq */
	assert(bbp_ble_sealer_unseal_frame(&comp_sealer, sink.ctrl_frames[2], sink.ctrl_lens[2],
					   dec_buf, sizeof(dec_buf), &dec_len) == BBP_BLE_OK);
	assert(sink.data_count == 4U); /* 75+75+75+13 = 238B */
	re_pos = 0U;
	for (i = 0U; i < sink.data_count; ++i) {
		bbp_ble_frame_t df;
		bbp_ble_audio_chunk_t chunk;
		assert(sink.data_lens[i] <= 97U);
		assert(bbp_ble_sealer_unseal_frame(&comp_sealer, sink.data_frames[i],
						   sink.data_lens[i], dec_buf, sizeof(dec_buf),
						   &dec_len) == BBP_BLE_OK);
		assert(bbp_ble_decode_frame(dec_buf, dec_len, &df) == BBP_BLE_OK);
		assert(bbp_ble_decode_audio_chunk(&df, &chunk) == BBP_BLE_OK);
		assert(chunk.seq == (uint16_t)i);
		memcpy(reassembled + re_pos, chunk.audio_data, chunk.audio_len);
		re_pos += chunk.audio_len;
	}
	assert(re_pos == 238U && memcmp(reassembled, sample_audio, 238U) == 0);

	/* 实时录音传入 238B 超长音频块时，加密自动拆分为 4 帧连续 seq 且零丢包 */
	sink.data_count = 0U;
	assert(bb_app_on_button_edge(&app, true, 4200U, true, false));
	bb_app_tick(&app, 5050U);
	/* 消耗 PTT_PRESS 加密控制帧同步 rx_seq */
	assert(bbp_ble_sealer_unseal_frame(&comp_sealer, sink.ctrl_frames[3], sink.ctrl_lens[3],
					   dec_buf, sizeof(dec_buf), &dec_len) == BBP_BLE_OK);
	assert(bb_app_record_audio_chunk(&app, sample_audio, 238U, 5100U));
	assert(sink.data_count == 4U);
	re_pos = 0U;
	for (i = 0U; i < sink.data_count; ++i) {
		bbp_ble_frame_t df;
		bbp_ble_audio_chunk_t chunk;
		assert(sink.data_lens[i] <= 97U);
		assert(bbp_ble_sealer_unseal_frame(&comp_sealer, sink.data_frames[i],
						   sink.data_lens[i], dec_buf, sizeof(dec_buf),
						   &dec_len) == BBP_BLE_OK);
		assert(bbp_ble_decode_frame(dec_buf, dec_len, &df) == BBP_BLE_OK);
		assert(bbp_ble_decode_audio_chunk(&df, &chunk) == BBP_BLE_OK);
		assert(chunk.seq == (uint16_t)i);
		memcpy(reassembled + re_pos, chunk.audio_data, chunk.audio_len);
		re_pos += chunk.audio_len;
	}
	assert(re_pos == 238U && memcmp(reassembled, sample_audio, 238U) == 0);
}

static int hex_to_bytes_exact(const char *hex, uint8_t *out, size_t max_len, size_t *out_len)
{
	size_t slen = strlen(hex);
	size_t i;

	if ((slen % 2U) != 0U || (slen / 2U) > max_len) {
		return -1;
	}
	for (i = 0U; i < slen / 2U; ++i) {
		int hi = hex_nibble(hex[i * 2U]);
		int lo = hex_nibble(hex[i * 2U + 1U]);

		if (hi < 0 || lo < 0) {
			return -1;
		}
		out[i] = (uint8_t)((hi << 4) | lo);
	}
	*out_len = slen / 2U;
	return 0;
}

static void print_hex_bytes(const uint8_t *buf, size_t len)
{
	size_t i;

	for (i = 0U; i < len; ++i) {
		printf("%02x", (unsigned int)buf[i]);
	}
}

static int cli_verify_crypto_vector(int argc, char **argv)
{
	uint8_t psk[32], ch[16], dn[8], cn[8], hdr[4], pt[256];
	uint8_t auth_k[32], proof[32], enc_k[32], mac_k[32], sealed[256], dec[256];
	size_t l_psk = 0U, l_ch = 0U, l_dn = 0U, l_cn = 0U, l_hdr = 0U, l_pt = 0U;
	size_t sealed_len = 0U, dec_len = 0U;
	const char *dev_id;
	uint32_t dir;
	uint64_t seq;

	if (argc != 11) {
		return 2;
	}
	if (hex_to_bytes_exact(argv[2], psk, sizeof(psk), &l_psk) != 0 || l_psk != 32U ||
	    hex_to_bytes_exact(argv[4], ch, sizeof(ch), &l_ch) != 0 || l_ch != 16U ||
	    hex_to_bytes_exact(argv[5], dn, sizeof(dn), &l_dn) != 0 || l_dn != 8U ||
	    hex_to_bytes_exact(argv[6], cn, sizeof(cn), &l_cn) != 0 || l_cn != 8U ||
	    hex_to_bytes_exact(argv[9], hdr, sizeof(hdr), &l_hdr) != 0 || l_hdr != 4U ||
	    hex_to_bytes_exact(argv[10], pt, sizeof(pt), &l_pt) != 0) {
		return 3;
	}
	dev_id = argv[3];
	dir = (uint32_t)strtoul(argv[7], NULL, 10);
	seq = (uint64_t)strtoull(argv[8], NULL, 10);

	assert(bbp_ble_derive_auth_key(psk, auth_k) == BBP_BLE_OK);
	assert(bbp_ble_compute_auth_proof(auth_k, ch, dev_id, dn, proof) == BBP_BLE_OK);
	assert(bbp_ble_derive_seal_keys(psk, ch, dn, cn, dev_id, enc_k, mac_k) == BBP_BLE_OK);
	assert(bbp_ble_seal_payload(enc_k, mac_k, dev_id, hdr, dir, seq,
				    pt, l_pt, sealed, sizeof(sealed), &sealed_len) == BBP_BLE_OK);
	assert(bbp_ble_unseal_payload(enc_k, mac_k, dev_id, hdr, dir, seq,
				      sealed, sealed_len, dec, sizeof(dec), &dec_len) ==
	       BBP_BLE_OK);
	assert(dec_len == l_pt && memcmp(dec, pt, l_pt) == 0);

	printf("{\"auth_key_hex\":\"");
	print_hex_bytes(auth_k, sizeof(auth_k));
	printf("\",\"proof_hex\":\"");
	print_hex_bytes(proof, sizeof(proof));
	printf("\",\"enc_key_hex\":\"");
	print_hex_bytes(enc_k, sizeof(enc_k));
	printf("\",\"mac_key_hex\":\"");
	print_hex_bytes(mac_k, sizeof(mac_k));
	printf("\",\"ciphertext_hex\":\"");
	print_hex_bytes(sealed, sealed_len);
	printf("\"}\n");
	return 0;
}

int main(int argc, char **argv)
{
	if (argc == 3 && strcmp(argv[1], "--decode-hex") == 0) {
		return cli_decode_hex_vector(argv[2]);
	}
	if (argc >= 2 && strcmp(argv[1], "--verify-crypto") == 0) {
		return cli_verify_crypto_vector(argc, argv);
	}

	verify_prototype_bindings();
	test_ble_proto_codec_and_vectors();
	test_approval_timeout_and_press_shield();
	test_double_press_bot_switch_ptt_and_offline_ring();
	test_console_whitelist_and_reset_guard();
	test_mutual_auth_encrypted_session_and_offline_replay();
	printf("BOTBOD_ZEPHYR_HOST_TESTS_PASSED\n");
	return 0;
}
