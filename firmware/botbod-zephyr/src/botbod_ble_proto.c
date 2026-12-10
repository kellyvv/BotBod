/*
 * Copyright (c) 2026 BotBod Contributors
 *
 * SPDX-License-Identifier: Apache-2.0
 */

#include "botbod_ble_proto.h"

#include <string.h>

static void put_be16(uint8_t *dst, uint16_t val)
{
	dst[0] = (uint8_t)((val >> 8) & 0xFFU);
	dst[1] = (uint8_t)(val & 0xFFU);
}

static uint16_t get_be16(const uint8_t *src)
{
	return (uint16_t)(((uint16_t)src[0] << 8) | (uint16_t)src[1]);
}

static size_t c99_strnlen(const char *s, size_t max_len)
{
	size_t n = 0U;

	while (n < max_len && s[n] != '\0') {
		n++;
	}
	return n;
}

bool bbp_ble_is_valid_frame_type(uint8_t raw_type)
{
	return raw_type >= (uint8_t)BBP_BLE_FRAME_PING &&
	       raw_type <= (uint8_t)BBP_BLE_FRAME_ERROR;
}

bool bbp_ble_is_valid_gesture(uint8_t raw_gesture)
{
	return raw_gesture >= (uint8_t)BBP_BLE_GESTURE_PTT_PRESS &&
	       raw_gesture <= (uint8_t)BBP_BLE_GESTURE_BOT_NEXT;
}

const char *bbp_ble_frame_type_name(bbp_ble_frame_type_t frame_type)
{
	switch (frame_type) {
	case BBP_BLE_FRAME_PING:
		return "ping";
	case BBP_BLE_FRAME_STATUS:
		return "status";
	case BBP_BLE_FRAME_AUTH_CHALLENGE:
		return "auth_challenge";
	case BBP_BLE_FRAME_AUTH_PROOF:
		return "auth_proof";
	case BBP_BLE_FRAME_GESTURE:
		return "gesture";
	case BBP_BLE_FRAME_APPROVAL_PROMPT:
		return "approval_prompt";
	case BBP_BLE_FRAME_AUDIO_CHUNK:
		return "audio_chunk";
	case BBP_BLE_FRAME_QUEUE_ACK:
		return "queue_ack";
	case BBP_BLE_FRAME_BOT_SWITCH:
		return "bot_switch";
	case BBP_BLE_FRAME_ERROR:
		return "error";
	default:
		return "unknown";
	}
}

const char *bbp_ble_gesture_name(bbp_ble_gesture_t gesture)
{
	switch (gesture) {
	case BBP_BLE_GESTURE_PTT_PRESS:
		return "ptt_press";
	case BBP_BLE_GESTURE_PTT_RELEASE:
		return "ptt_release";
	case BBP_BLE_GESTURE_DOUBLE_PRESS:
		return "double_press";
	case BBP_BLE_GESTURE_LONG_PRESS:
		return "long_press";
	case BBP_BLE_GESTURE_APPROVAL_APPROVE:
		return "approval_approve";
	case BBP_BLE_GESTURE_APPROVAL_DENY:
		return "approval_deny";
	case BBP_BLE_GESTURE_BOT_NEXT:
		return "bot_next";
	default:
		return "unknown";
	}
}

bbp_ble_rc_t bbp_ble_encode_frame(bbp_ble_frame_type_t frame_type, uint8_t flags,
				  const uint8_t *payload, size_t payload_len,
				  uint8_t *out, size_t out_cap, size_t *out_len)
{
	size_t total_len;

	if (out == NULL || out_len == NULL) {
		return BBP_BLE_ERR_NULL;
	}
	if (payload_len > 0U && payload == NULL) {
		return BBP_BLE_ERR_NULL;
	}
	if (!bbp_ble_is_valid_frame_type((uint8_t)frame_type)) {
		return BBP_BLE_ERR_BAD_TYPE;
	}
	if ((flags & BBP_BLE_FLAG_RESERVED_MASK) != 0U) {
		return BBP_BLE_ERR_RESERVED_FLAGS;
	}
	if (payload_len > BBP_BLE_MAX_PAYLOAD_LEN) {
		return BBP_BLE_ERR_TOO_LONG;
	}

	total_len = BBP_BLE_HEADER_LEN + payload_len;
	if (out_cap < total_len) {
		return BBP_BLE_ERR_BUF_SMALL;
	}

	out[0] = BBP_BLE_MAGIC_0;
	out[1] = BBP_BLE_MAGIC_1;
	out[2] = (uint8_t)((BBP_BLE_VERSION << 4) | ((uint8_t)frame_type & 0x0FU));
	out[3] = flags;
	if (payload_len > 0U) {
		memcpy(out + BBP_BLE_HEADER_LEN, payload, payload_len);
	}
	*out_len = total_len;
	return BBP_BLE_OK;
}

bbp_ble_rc_t bbp_ble_decode_frame(const uint8_t *raw, size_t raw_len,
				  bbp_ble_frame_t *out_frame)
{
	uint8_t ver;
	uint8_t ftype;
	uint8_t flags;

	if (raw == NULL || out_frame == NULL) {
		return BBP_BLE_ERR_NULL;
	}
	if (raw_len < BBP_BLE_HEADER_LEN) {
		return BBP_BLE_ERR_TOO_SHORT;
	}
	if (raw_len > BBP_BLE_MAX_FRAME_LEN) {
		return BBP_BLE_ERR_TOO_LONG;
	}
	if (raw[0] != BBP_BLE_MAGIC_0 || raw[1] != BBP_BLE_MAGIC_1) {
		return BBP_BLE_ERR_BAD_MAGIC;
	}

	ver = (uint8_t)((raw[2] >> 4) & 0x0FU);
	ftype = (uint8_t)(raw[2] & 0x0FU);
	flags = raw[3];

	if (ver != BBP_BLE_VERSION) {
		return BBP_BLE_ERR_BAD_VERSION;
	}
	if (!bbp_ble_is_valid_frame_type(ftype)) {
		return BBP_BLE_ERR_BAD_TYPE;
	}
	if ((flags & BBP_BLE_FLAG_RESERVED_MASK) != 0U) {
		return BBP_BLE_ERR_RESERVED_FLAGS;
	}

	out_frame->version = ver;
	out_frame->frame_type = (bbp_ble_frame_type_t)ftype;
	out_frame->flags = flags;
	out_frame->payload_len = raw_len - BBP_BLE_HEADER_LEN;
	out_frame->payload = out_frame->payload_len > 0U ? (raw + BBP_BLE_HEADER_LEN) : NULL;
	return BBP_BLE_OK;
}

bbp_ble_rc_t bbp_ble_encode_gesture(bbp_ble_gesture_t gesture, bool has_button_index,
				    uint8_t button_index, uint8_t flags,
				    uint8_t *out, size_t out_cap, size_t *out_len)
{
	uint8_t body[2];
	size_t body_len = 1U;

	if (!bbp_ble_is_valid_gesture((uint8_t)gesture)) {
		return BBP_BLE_ERR_BAD_PAYLOAD;
	}
	body[0] = (uint8_t)gesture;
	if (has_button_index) {
		body[1] = button_index;
		body_len = 2U;
	}
	return bbp_ble_encode_frame(BBP_BLE_FRAME_GESTURE, flags, body, body_len,
				    out, out_cap, out_len);
}

bbp_ble_rc_t bbp_ble_decode_gesture(const bbp_ble_frame_t *frame,
				    bbp_ble_gesture_payload_t *out_gesture)
{
	if (frame == NULL || out_gesture == NULL) {
		return BBP_BLE_ERR_NULL;
	}
	if (frame->frame_type != BBP_BLE_FRAME_GESTURE) {
		return BBP_BLE_ERR_BAD_TYPE;
	}
	if (frame->payload == NULL || frame->payload_len < 1U || frame->payload_len > 2U) {
		return BBP_BLE_ERR_BAD_PAYLOAD;
	}
	if (!bbp_ble_is_valid_gesture(frame->payload[0])) {
		return BBP_BLE_ERR_BAD_PAYLOAD;
	}

	out_gesture->gesture = (bbp_ble_gesture_t)frame->payload[0];
	if (frame->payload_len == 2U) {
		out_gesture->has_button_index = true;
		out_gesture->button_index = frame->payload[1];
	} else {
		out_gesture->has_button_index = false;
		out_gesture->button_index = 0U;
	}
	return BBP_BLE_OK;
}

bbp_ble_rc_t bbp_ble_encode_audio_chunk(uint16_t seq, const uint8_t *audio_data,
					size_t audio_len, uint8_t flags,
					uint8_t *out, size_t out_cap, size_t *out_len)
{
	uint8_t body[BBP_BLE_MAX_PAYLOAD_LEN];

	if (audio_len > 0U && audio_data == NULL) {
		return BBP_BLE_ERR_NULL;
	}
	if (audio_len > BBP_BLE_MAX_AUDIO_DATA_LEN) {
		return BBP_BLE_ERR_TOO_LONG;
	}
	put_be16(body, seq);
	if (audio_len > 0U) {
		memcpy(body + BBP_BLE_AUDIO_SEQ_LEN, audio_data, audio_len);
	}
	return bbp_ble_encode_frame(BBP_BLE_FRAME_AUDIO_CHUNK, flags,
				    body, BBP_BLE_AUDIO_SEQ_LEN + audio_len,
				    out, out_cap, out_len);
}

bbp_ble_rc_t bbp_ble_decode_audio_chunk(const bbp_ble_frame_t *frame,
					bbp_ble_audio_chunk_t *out_chunk)
{
	if (frame == NULL || out_chunk == NULL) {
		return BBP_BLE_ERR_NULL;
	}
	if (frame->frame_type != BBP_BLE_FRAME_AUDIO_CHUNK) {
		return BBP_BLE_ERR_BAD_TYPE;
	}
	if (frame->payload == NULL || frame->payload_len < BBP_BLE_AUDIO_SEQ_LEN) {
		return BBP_BLE_ERR_BAD_PAYLOAD;
	}
	out_chunk->seq = get_be16(frame->payload);
	out_chunk->audio_len = frame->payload_len - BBP_BLE_AUDIO_SEQ_LEN;
	out_chunk->audio_data =
		out_chunk->audio_len > 0U ? (frame->payload + BBP_BLE_AUDIO_SEQ_LEN) : NULL;
	return BBP_BLE_OK;
}

bbp_ble_rc_t bbp_ble_encode_status(const bbp_ble_status_t *status, uint8_t flags,
				   uint8_t *out, size_t out_cap, size_t *out_len)
{
	uint8_t body[BBP_BLE_STATUS_PAYLOAD_LEN];

	if (status == NULL) {
		return BBP_BLE_ERR_NULL;
	}
	body[0] = status->battery_pct;
	body[1] = status->fw_major;
	body[2] = status->fw_minor;
	body[3] = status->fw_patch;
	put_be16(body + 4, status->offline_segments);
	body[6] = status->mode;
	body[7] = status->error_code;
	body[8] = status->active_bot;
	body[9] = status->status_flags;

	return bbp_ble_encode_frame(BBP_BLE_FRAME_STATUS, flags, body, sizeof(body),
				    out, out_cap, out_len);
}

bbp_ble_rc_t bbp_ble_decode_status(const bbp_ble_frame_t *frame,
				   bbp_ble_status_t *out_status)
{
	if (frame == NULL || out_status == NULL) {
		return BBP_BLE_ERR_NULL;
	}
	if (frame->frame_type != BBP_BLE_FRAME_STATUS) {
		return BBP_BLE_ERR_BAD_TYPE;
	}
	if (frame->payload == NULL || frame->payload_len < BBP_BLE_STATUS_PAYLOAD_LEN) {
		return BBP_BLE_ERR_BAD_PAYLOAD;
	}

	out_status->battery_pct = frame->payload[0];
	out_status->fw_major = frame->payload[1];
	out_status->fw_minor = frame->payload[2];
	out_status->fw_patch = frame->payload[3];
	out_status->offline_segments = get_be16(frame->payload + 4);
	out_status->mode = frame->payload[6];
	out_status->error_code = frame->payload[7];
	out_status->active_bot = frame->payload[8];
	out_status->status_flags = frame->payload[9];
	return BBP_BLE_OK;
}

bbp_ble_rc_t bbp_ble_encode_approval_prompt(const bbp_ble_approval_prompt_t *prompt,
					    uint8_t flags, uint8_t *out, size_t out_cap,
					    size_t *out_len)
{
	uint8_t body[BBP_BLE_MAX_PAYLOAD_LEN];
	size_t id_len;
	size_t sum_len;
	size_t total;

	if (prompt == NULL) {
		return BBP_BLE_ERR_NULL;
	}
	id_len = c99_strnlen(prompt->approval_id, BBP_BLE_APPROVAL_ID_MAX + 1U);
	sum_len = c99_strnlen(prompt->summary, BBP_BLE_APPROVAL_SUMMARY_MAX + 1U);
	if (id_len == 0U || id_len > BBP_BLE_APPROVAL_ID_MAX ||
	    sum_len > BBP_BLE_APPROVAL_SUMMARY_MAX) {
		return BBP_BLE_ERR_BAD_PAYLOAD;
	}
	total = 5U + id_len + sum_len;
	if (total > BBP_BLE_MAX_PAYLOAD_LEN) {
		return BBP_BLE_ERR_TOO_LONG;
	}

	body[0] = (uint8_t)id_len;
	body[1] = (uint8_t)sum_len;
	put_be16(body + 2, prompt->ttl_seconds);
	body[4] = prompt->risk_level;
	memcpy(body + 5, prompt->approval_id, id_len);
	if (sum_len > 0U) {
		memcpy(body + 5 + id_len, prompt->summary, sum_len);
	}
	return bbp_ble_encode_frame(BBP_BLE_FRAME_APPROVAL_PROMPT, flags, body, total,
				    out, out_cap, out_len);
}

bbp_ble_rc_t bbp_ble_decode_approval_prompt(const bbp_ble_frame_t *frame,
					    bbp_ble_approval_prompt_t *out_prompt)
{
	size_t id_len;
	size_t sum_len;

	if (frame == NULL || out_prompt == NULL) {
		return BBP_BLE_ERR_NULL;
	}
	if (frame->frame_type != BBP_BLE_FRAME_APPROVAL_PROMPT) {
		return BBP_BLE_ERR_BAD_TYPE;
	}
	if (frame->payload == NULL || frame->payload_len < 5U) {
		return BBP_BLE_ERR_BAD_PAYLOAD;
	}

	id_len = frame->payload[0];
	sum_len = frame->payload[1];
	if (id_len == 0U || id_len > BBP_BLE_APPROVAL_ID_MAX ||
	    sum_len > BBP_BLE_APPROVAL_SUMMARY_MAX ||
	    5U + id_len + sum_len != frame->payload_len) {
		return BBP_BLE_ERR_BAD_PAYLOAD;
	}

	memset(out_prompt, 0, sizeof(*out_prompt));
	out_prompt->ttl_seconds = get_be16(frame->payload + 2);
	out_prompt->risk_level = frame->payload[4];
	memcpy(out_prompt->approval_id, frame->payload + 5, id_len);
	out_prompt->approval_id[id_len] = '\0';
	if (sum_len > 0U) {
		memcpy(out_prompt->summary, frame->payload + 5 + id_len, sum_len);
	}
	out_prompt->summary[sum_len] = '\0';
	return BBP_BLE_OK;
}

static void put_be32(uint8_t *dst, uint32_t v)
{
	dst[0] = (uint8_t)((v >> 24) & 0xFFU);
	dst[1] = (uint8_t)((v >> 16) & 0xFFU);
	dst[2] = (uint8_t)((v >> 8) & 0xFFU);
	dst[3] = (uint8_t)(v & 0xFFU);
}

static uint32_t get_be32(const uint8_t *src)
{
	return ((uint32_t)src[0] << 24) | ((uint32_t)src[1] << 16) |
	       ((uint32_t)src[2] << 8) | (uint32_t)src[3];
}

static void put_be64(uint8_t *dst, uint64_t v)
{
	put_be32(dst, (uint32_t)((v >> 32) & 0xFFFFFFFFULL));
	put_be32(dst + 4, (uint32_t)(v & 0xFFFFFFFFULL));
}

static uint64_t get_be64(const uint8_t *src)
{
	return ((uint64_t)get_be32(src) << 32) | (uint64_t)get_be32(src + 4);
}

bbp_ble_rc_t bbp_ble_encode_queue_ack(const bbp_ble_queue_ack_t *ack, uint8_t flags,
				      uint8_t *out, size_t out_cap, size_t *out_len)
{
	uint8_t body[23];

	if (ack == NULL) {
		return BBP_BLE_ERR_NULL;
	}
	if (ack->op < BBP_BLE_QUEUE_OP_QUERY_STATUS || ack->op > BBP_BLE_QUEUE_OP_SEGMENT_META) {
		return BBP_BLE_ERR_BAD_PAYLOAD;
	}
	if (ack->op == BBP_BLE_QUEUE_OP_SEGMENT_META) {
		const bbp_ble_segment_info_t *info = &ack->segment_info;

		if (!ack->has_segment_info) {
			return BBP_BLE_ERR_BAD_PAYLOAD;
		}
		body[0] = (uint8_t)ack->op;
		put_be16(body + 1, info->segment_id);
		body[3] = info->codec;
		put_be16(body + 4, info->sample_rate_hz);
		body[6] = info->channels;
		put_be16(body + 7, info->frame_bytes);
		put_be16(body + 9, info->frame_duration_us);
		put_be32(body + 11, info->total_bytes);
		put_be64(body + 15, info->start_unix_ms);
		return bbp_ble_encode_frame(BBP_BLE_FRAME_QUEUE_ACK, flags, body, 23U,
					    out, out_cap, out_len);
	}
	body[0] = (uint8_t)ack->op;
	put_be16(body + 1, ack->segment_id);
	return bbp_ble_encode_frame(BBP_BLE_FRAME_QUEUE_ACK, flags, body, 3U,
				    out, out_cap, out_len);
}

bbp_ble_rc_t bbp_ble_decode_queue_ack(const bbp_ble_frame_t *frame,
				      bbp_ble_queue_ack_t *out_ack)
{
	uint8_t op;

	if (frame == NULL || out_ack == NULL) {
		return BBP_BLE_ERR_NULL;
	}
	if (frame->frame_type != BBP_BLE_FRAME_QUEUE_ACK) {
		return BBP_BLE_ERR_BAD_TYPE;
	}
	if (frame->payload == NULL || frame->payload_len < 3U) {
		return BBP_BLE_ERR_BAD_PAYLOAD;
	}
	op = frame->payload[0];
	if (op < (uint8_t)BBP_BLE_QUEUE_OP_QUERY_STATUS ||
	    op > (uint8_t)BBP_BLE_QUEUE_OP_SEGMENT_META) {
		return BBP_BLE_ERR_BAD_PAYLOAD;
	}
	memset(out_ack, 0, sizeof(*out_ack));
	out_ack->op = (bbp_ble_queue_op_t)op;
	out_ack->segment_id = get_be16(frame->payload + 1);
	if (out_ack->op == BBP_BLE_QUEUE_OP_SEGMENT_META) {
		if (frame->payload_len != 23U) {
			return BBP_BLE_ERR_BAD_PAYLOAD;
		}
		out_ack->has_segment_info = true;
		out_ack->segment_info.segment_id = out_ack->segment_id;
		out_ack->segment_info.codec = frame->payload[3];
		out_ack->segment_info.sample_rate_hz = get_be16(frame->payload + 4);
		out_ack->segment_info.channels = frame->payload[6];
		out_ack->segment_info.frame_bytes = get_be16(frame->payload + 7);
		out_ack->segment_info.frame_duration_us = get_be16(frame->payload + 9);
		out_ack->segment_info.total_bytes = get_be32(frame->payload + 11);
		out_ack->segment_info.start_unix_ms = get_be64(frame->payload + 15);
	}
	return BBP_BLE_OK;
}

bbp_ble_rc_t bbp_ble_encode_bot_switch(const bbp_ble_bot_switch_t *sw, uint8_t flags,
				       uint8_t *out, size_t out_cap, size_t *out_len)
{
	uint8_t body[BBP_BLE_MAX_PAYLOAD_LEN];
	size_t id_len;

	if (sw == NULL) {
		return BBP_BLE_ERR_NULL;
	}
	if (sw->action < BBP_BLE_BOT_ACTION_REQUEST || sw->action > BBP_BLE_BOT_ACTION_PREV) {
		return BBP_BLE_ERR_BAD_PAYLOAD;
	}
	id_len = c99_strnlen(sw->bot_id, BBP_BLE_BOT_ID_MAX + 1U);
	if (id_len > BBP_BLE_BOT_ID_MAX) {
		return BBP_BLE_ERR_TOO_LONG;
	}

	body[0] = (uint8_t)sw->action;
	body[1] = sw->bot_index;
	body[2] = (uint8_t)id_len;
	if (id_len > 0U) {
		memcpy(body + 3, sw->bot_id, id_len);
	}
	return bbp_ble_encode_frame(BBP_BLE_FRAME_BOT_SWITCH, flags, body, 3U + id_len,
				    out, out_cap, out_len);
}

bbp_ble_rc_t bbp_ble_decode_bot_switch(const bbp_ble_frame_t *frame,
				       bbp_ble_bot_switch_t *out_sw)
{
	uint8_t action;
	size_t id_len;

	if (frame == NULL || out_sw == NULL) {
		return BBP_BLE_ERR_NULL;
	}
	if (frame->frame_type != BBP_BLE_FRAME_BOT_SWITCH) {
		return BBP_BLE_ERR_BAD_TYPE;
	}
	if (frame->payload == NULL || frame->payload_len < 3U) {
		return BBP_BLE_ERR_BAD_PAYLOAD;
	}
	action = frame->payload[0];
	if (action < (uint8_t)BBP_BLE_BOT_ACTION_REQUEST ||
	    action > (uint8_t)BBP_BLE_BOT_ACTION_PREV) {
		return BBP_BLE_ERR_BAD_PAYLOAD;
	}
	id_len = frame->payload[2];
	if (id_len > BBP_BLE_BOT_ID_MAX || 3U + id_len != frame->payload_len) {
		return BBP_BLE_ERR_BAD_PAYLOAD;
	}

	memset(out_sw, 0, sizeof(*out_sw));
	out_sw->action = (bbp_ble_bot_action_t)action;
	out_sw->bot_index = frame->payload[1];
	if (id_len > 0U) {
		memcpy(out_sw->bot_id, frame->payload + 3, id_len);
	}
	out_sw->bot_id[id_len] = '\0';
	return BBP_BLE_OK;
}

bbp_ble_rc_t bbp_ble_encode_error(const bbp_ble_error_payload_t *err, uint8_t flags,
				  uint8_t *out, size_t out_cap, size_t *out_len)
{
	uint8_t body[BBP_BLE_MAX_PAYLOAD_LEN];
	size_t detail_len;

	if (err == NULL) {
		return BBP_BLE_ERR_NULL;
	}
	detail_len = c99_strnlen(err->detail, BBP_BLE_ERROR_DETAIL_MAX + 1U);
	if (detail_len > BBP_BLE_ERROR_DETAIL_MAX) {
		return BBP_BLE_ERR_TOO_LONG;
	}

	body[0] = err->origin_frame_type;
	put_be16(body + 1, err->error_code);
	body[3] = (uint8_t)detail_len;
	if (detail_len > 0U) {
		memcpy(body + 4, err->detail, detail_len);
	}
	return bbp_ble_encode_frame(BBP_BLE_FRAME_ERROR, flags, body, 4U + detail_len,
				    out, out_cap, out_len);
}

bbp_ble_rc_t bbp_ble_decode_error(const bbp_ble_frame_t *frame,
				  bbp_ble_error_payload_t *out_err)
{
	size_t detail_len;

	if (frame == NULL || out_err == NULL) {
		return BBP_BLE_ERR_NULL;
	}
	if (frame->frame_type != BBP_BLE_FRAME_ERROR) {
		return BBP_BLE_ERR_BAD_TYPE;
	}
	if (frame->payload == NULL || frame->payload_len < 4U) {
		return BBP_BLE_ERR_BAD_PAYLOAD;
	}
	detail_len = frame->payload[3];
	if (detail_len > BBP_BLE_ERROR_DETAIL_MAX || 4U + detail_len != frame->payload_len) {
		return BBP_BLE_ERR_BAD_PAYLOAD;
	}

	memset(out_err, 0, sizeof(*out_err));
	out_err->origin_frame_type = frame->payload[0];
	out_err->error_code = get_be16(frame->payload + 1);
	if (detail_len > 0U) {
		memcpy(out_err->detail, frame->payload + 4, detail_len);
	}
	out_err->detail[detail_len] = '\0';
	return BBP_BLE_OK;
}

/* ---------------- 双向认证挑战与证明帧编解码 ---------------- */

bbp_ble_rc_t bbp_ble_encode_auth_challenge(const bbp_ble_auth_challenge_t *ch, uint8_t flags,
					   uint8_t *out, size_t out_cap, size_t *out_len)
{
	uint8_t body[BBP_BLE_AUTH_CHALLENGE_LEN + 8U];

	if (ch == NULL) {
		return BBP_BLE_ERR_NULL;
	}
	memcpy(body, ch->challenge, BBP_BLE_AUTH_CHALLENGE_LEN);
	put_be64(body + BBP_BLE_AUTH_CHALLENGE_LEN, ch->timestamp_ms);
	return bbp_ble_encode_frame(BBP_BLE_FRAME_AUTH_CHALLENGE, flags, body, sizeof(body),
				    out, out_cap, out_len);
}

bbp_ble_rc_t bbp_ble_decode_auth_challenge(const bbp_ble_frame_t *frame,
					   bbp_ble_auth_challenge_t *out_ch)
{
	if (frame == NULL || out_ch == NULL) {
		return BBP_BLE_ERR_NULL;
	}
	if (frame->frame_type != BBP_BLE_FRAME_AUTH_CHALLENGE) {
		return BBP_BLE_ERR_BAD_TYPE;
	}
	if (frame->payload == NULL ||
	    frame->payload_len != (BBP_BLE_AUTH_CHALLENGE_LEN + 8U)) {
		return BBP_BLE_ERR_BAD_PAYLOAD;
	}
	memcpy(out_ch->challenge, frame->payload, BBP_BLE_AUTH_CHALLENGE_LEN);
	out_ch->timestamp_ms = get_be64(frame->payload + BBP_BLE_AUTH_CHALLENGE_LEN);
	return BBP_BLE_OK;
}

bbp_ble_rc_t bbp_ble_encode_auth_proof(const bbp_ble_auth_proof_t *proof, uint8_t flags,
				       uint8_t *out, size_t out_cap, size_t *out_len)
{
	uint8_t body[BBP_BLE_AUTH_NONCE_LEN + BBP_BLE_AUTH_PROOF_LEN];
	uint8_t effective_flags;

	if (proof == NULL) {
		return BBP_BLE_ERR_NULL;
	}
	effective_flags = flags;
	if (proof->is_companion_confirm) {
		effective_flags |= BBP_BLE_FLAG_END_OF_STREAM;
	}
	memcpy(body, proof->nonce, BBP_BLE_AUTH_NONCE_LEN);
	memcpy(body + BBP_BLE_AUTH_NONCE_LEN, proof->proof, BBP_BLE_AUTH_PROOF_LEN);
	return bbp_ble_encode_frame(BBP_BLE_FRAME_AUTH_PROOF, effective_flags, body, sizeof(body),
				    out, out_cap, out_len);
}

bbp_ble_rc_t bbp_ble_decode_auth_proof(const bbp_ble_frame_t *frame,
				       bbp_ble_auth_proof_t *out_proof)
{
	if (frame == NULL || out_proof == NULL) {
		return BBP_BLE_ERR_NULL;
	}
	if (frame->frame_type != BBP_BLE_FRAME_AUTH_PROOF) {
		return BBP_BLE_ERR_BAD_TYPE;
	}
	if (frame->payload == NULL ||
	    frame->payload_len != (BBP_BLE_AUTH_NONCE_LEN + BBP_BLE_AUTH_PROOF_LEN)) {
		return BBP_BLE_ERR_BAD_PAYLOAD;
	}
	memcpy(out_proof->nonce, frame->payload, BBP_BLE_AUTH_NONCE_LEN);
	memcpy(out_proof->proof, frame->payload + BBP_BLE_AUTH_NONCE_LEN, BBP_BLE_AUTH_PROOF_LEN);
	out_proof->is_companion_confirm = (frame->flags & BBP_BLE_FLAG_END_OF_STREAM) != 0U;
	return BBP_BLE_OK;
}

/* ---------------- 纯 C99 零三方依赖 SHA-256 / HMAC / HKDF ---------------- */

void bbp_ble_secure_zero(void *ptr, size_t len)
{
	volatile uint8_t *p = (volatile uint8_t *)ptr;

	if (ptr == NULL) {
		return;
	}
	while (len > 0U) {
		*p++ = 0U;
		len--;
	}
}

bool bbp_ble_ct_equal(const uint8_t *a, const uint8_t *b, size_t len)
{
	uint8_t diff = 0U;
	size_t i;

	if (a == NULL || b == NULL) {
		return false;
	}
	for (i = 0U; i < len; ++i) {
		diff |= (uint8_t)(a[i] ^ b[i]);
	}
	return diff == 0U;
}

typedef struct {
	uint32_t state[8];
	uint64_t bitlen;
	uint8_t data[64];
	size_t datalen;
} bb_sha256_ctx_t;

static const uint32_t k_sha256_round[64] = {
	0x428a2f98U, 0x71374491U, 0xb5c0fbcfU, 0xe9b5dba5U, 0x3956c25bU, 0x59f111f1U, 0x923f82a4U,
	0xab1c5ed5U, 0xd807aa98U, 0x12835b01U, 0x243185beU, 0x550c7dc3U, 0x72be5d74U, 0x80deb1feU,
	0x9bdc06a7U, 0xc19bf174U, 0xe49b69c1U, 0xefbe4786U, 0x0fc19dc6U, 0x240ca1ccU, 0x2de92c6fU,
	0x4a7484aaU, 0x5cb0a9dcU, 0x76f988daU, 0x983e5152U, 0xa831c66dU, 0xb00327c8U, 0xbf597fc7U,
	0xc6e00bf3U, 0xd5a79147U, 0x06ca6351U, 0x14292967U, 0x27b70a85U, 0x2e1b2138U, 0x4d2c6dfcU,
	0x53380d13U, 0x650a7354U, 0x766a0abbU, 0x81c2c92eU, 0x92722c85U, 0xa2bfe8a1U, 0xa81a664bU,
	0xc24b8b70U, 0xc76c51a3U, 0xd192e819U, 0xd6990624U, 0xf40e3585U, 0x106aa070U, 0x19a4c116U,
	0x1e376c08U, 0x2748774cU, 0x34b0bcb5U, 0x391c0cb3U, 0x4ed8aa4aU, 0x5b9cca4fU, 0x682e6ff3U,
	0x748f82eeU, 0x78a5636fU, 0x84c87814U, 0x8cc70208U, 0x90befffaU, 0xa4506cebU, 0xbef9a3f7U,
	0xc67178f2U
};

static uint32_t rotr32(uint32_t x, uint32_t n)
{
	return (x >> n) | (x << (32U - n));
}

static void sha256_transform(bb_sha256_ctx_t *ctx, const uint8_t block[64])
{
	uint32_t m[64];
	uint32_t a, b, c, d, e, f, g, h;
	size_t i;

	for (i = 0U; i < 16U; ++i) {
		m[i] = get_be32(block + (i * 4U));
	}
	for (i = 16U; i < 64U; ++i) {
		uint32_t s0 = rotr32(m[i - 15U], 7U) ^ rotr32(m[i - 15U], 18U) ^ (m[i - 15U] >> 3U);
		uint32_t s1 = rotr32(m[i - 2U], 17U) ^ rotr32(m[i - 2U], 19U) ^ (m[i - 2U] >> 10U);

		m[i] = m[i - 16U] + s0 + m[i - 7U] + s1;
	}

	a = ctx->state[0];
	b = ctx->state[1];
	c = ctx->state[2];
	d = ctx->state[3];
	e = ctx->state[4];
	f = ctx->state[5];
	g = ctx->state[6];
	h = ctx->state[7];

	for (i = 0U; i < 64U; ++i) {
		uint32_t s1 = rotr32(e, 6U) ^ rotr32(e, 11U) ^ rotr32(e, 25U);
		uint32_t ch = (e & f) ^ ((~e) & g);
		uint32_t t1 = h + s1 + ch + k_sha256_round[i] + m[i];
		uint32_t s0 = rotr32(a, 2U) ^ rotr32(a, 13U) ^ rotr32(a, 22U);
		uint32_t maj = (a & b) ^ (a & c) ^ (b & c);
		uint32_t t2 = s0 + maj;

		h = g;
		g = f;
		f = e;
		e = d + t1;
		d = c;
		c = b;
		b = a;
		a = t1 + t2;
	}

	ctx->state[0] += a;
	ctx->state[1] += b;
	ctx->state[2] += c;
	ctx->state[3] += d;
	ctx->state[4] += e;
	ctx->state[5] += f;
	ctx->state[6] += g;
	ctx->state[7] += h;
}

static void sha256_init(bb_sha256_ctx_t *ctx)
{
	ctx->datalen = 0U;
	ctx->bitlen = 0ULL;
	ctx->state[0] = 0x6a09e667U;
	ctx->state[1] = 0xbb67ae85U;
	ctx->state[2] = 0x3c6ef372U;
	ctx->state[3] = 0xa54ff53aU;
	ctx->state[4] = 0x510e527fU;
	ctx->state[5] = 0x9b05688cU;
	ctx->state[6] = 0x1f83d9abU;
	ctx->state[7] = 0x5be0cd19U;
}

static void sha256_update(bb_sha256_ctx_t *ctx, const uint8_t *data, size_t len)
{
	size_t i;

	if (data == NULL || len == 0U) {
		return;
	}
	for (i = 0U; i < len; ++i) {
		ctx->data[ctx->datalen++] = data[i];
		if (ctx->datalen == 64U) {
			sha256_transform(ctx, ctx->data);
			ctx->bitlen += 512ULL;
			ctx->datalen = 0U;
		}
	}
}

static void sha256_final(bb_sha256_ctx_t *ctx, uint8_t out_digest[32])
{
	size_t i = ctx->datalen;

	ctx->bitlen += (uint64_t)ctx->datalen * 8ULL;
	ctx->data[i++] = 0x80U;
	if (i > 56U) {
		while (i < 64U) {
			ctx->data[i++] = 0U;
		}
		sha256_transform(ctx, ctx->data);
		i = 0U;
	}
	while (i < 56U) {
		ctx->data[i++] = 0U;
	}
	put_be64(ctx->data + 56, ctx->bitlen);
	sha256_transform(ctx, ctx->data);
	for (i = 0U; i < 8U; ++i) {
		put_be32(out_digest + (i * 4U), ctx->state[i]);
	}
	bbp_ble_secure_zero(ctx, sizeof(*ctx));
}

void bbp_ble_sha256(const uint8_t *data, size_t len, uint8_t out_digest[32])
{
	bb_sha256_ctx_t ctx;

	sha256_init(&ctx);
	sha256_update(&ctx, data, len);
	sha256_final(&ctx, out_digest);
}

typedef struct {
	bb_sha256_ctx_t inner;
	uint8_t opad[64];
} bb_hmac_ctx_t;

static void hmac_init(bb_hmac_ctx_t *ctx, const uint8_t *secret, size_t secret_len)
{
	uint8_t block[64];
	uint8_t ipad[64];
	size_t i;

	memset(block, 0, sizeof(block));
	if (secret_len > 64U) {
		bbp_ble_sha256(secret, secret_len, block);
	} else if (secret != NULL && secret_len > 0U) {
		memcpy(block, secret, secret_len);
	}
	for (i = 0U; i < 64U; ++i) {
		ipad[i] = (uint8_t)(block[i] ^ 0x36U);
		ctx->opad[i] = (uint8_t)(block[i] ^ 0x5cU);
	}
	sha256_init(&ctx->inner);
	sha256_update(&ctx->inner, ipad, sizeof(ipad));
	bbp_ble_secure_zero(block, sizeof(block));
	bbp_ble_secure_zero(ipad, sizeof(ipad));
}

static void hmac_update(bb_hmac_ctx_t *ctx, const uint8_t *data, size_t len)
{
	sha256_update(&ctx->inner, data, len);
}

static void hmac_final(bb_hmac_ctx_t *ctx, uint8_t out_digest[32])
{
	uint8_t inner_hash[32];
	bb_sha256_ctx_t outer;

	sha256_final(&ctx->inner, inner_hash);
	sha256_init(&outer);
	sha256_update(&outer, ctx->opad, sizeof(ctx->opad));
	sha256_update(&outer, inner_hash, sizeof(inner_hash));
	sha256_final(&outer, out_digest);
	bbp_ble_secure_zero(inner_hash, sizeof(inner_hash));
	bbp_ble_secure_zero(ctx, sizeof(*ctx));
}

void bbp_ble_hmac_sha256(const uint8_t *key, size_t key_len,
			 const uint8_t *data, size_t data_len,
			 uint8_t out_mac[32])
{
	bb_hmac_ctx_t ctx;

	hmac_init(&ctx, key, key_len);
	hmac_update(&ctx, data, data_len);
	hmac_final(&ctx, out_mac);
}

bbp_ble_rc_t bbp_ble_hkdf_sha256(const uint8_t *salt, size_t salt_len,
				 const uint8_t *ikm, size_t ikm_len,
				 const uint8_t *info, size_t info_len,
				 uint8_t *out, size_t out_len)
{
	uint8_t zero_salt[32];
	uint8_t prk[32];
	uint8_t t_block[32];
	size_t written = 0U;
	uint8_t counter = 1U;

	if (ikm == NULL || out == NULL) {
		return BBP_BLE_ERR_NULL;
	}
	if (out_len == 0U || out_len > 255U * 32U) {
		return BBP_BLE_ERR_BAD_PAYLOAD;
	}
	memset(zero_salt, 0, sizeof(zero_salt));
	if (salt == NULL || salt_len == 0U) {
		bbp_ble_hmac_sha256(zero_salt, sizeof(zero_salt), ikm, ikm_len, prk);
	} else {
		bbp_ble_hmac_sha256(salt, salt_len, ikm, ikm_len, prk);
	}

	while (written < out_len) {
		bb_hmac_ctx_t ctx;
		size_t take;

		hmac_init(&ctx, prk, sizeof(prk));
		if (counter > 1U) {
			hmac_update(&ctx, t_block, sizeof(t_block));
		}
		if (info != NULL && info_len > 0U) {
			hmac_update(&ctx, info, info_len);
		}
		hmac_update(&ctx, &counter, 1U);
		hmac_final(&ctx, t_block);

		take = out_len - written;
		if (take > sizeof(t_block)) {
			take = sizeof(t_block);
		}
		memcpy(out + written, t_block, take);
		written += take;
		counter++;
	}

	bbp_ble_secure_zero(prk, sizeof(prk));
	bbp_ble_secure_zero(t_block, sizeof(t_block));
	return BBP_BLE_OK;
}

/* ---------------- bb-ble-auth-v1 与 bb-ble-seal-v1 核心实现 ---------------- */

bbp_ble_rc_t bbp_ble_derive_auth_key(const uint8_t psk[BBP_BLE_AUTH_PSK_LEN],
				     uint8_t out_auth_key[BBP_BLE_AUTH_KEY_LEN])
{
	static const uint8_t k_salt[] = "botbod-ble-auth-v1-salt";
	static const uint8_t k_info[] = "bb-ble-auth-v1";

	if (psk == NULL || out_auth_key == NULL) {
		return BBP_BLE_ERR_NULL;
	}
	return bbp_ble_hkdf_sha256(k_salt, sizeof(k_salt) - 1U, psk, BBP_BLE_AUTH_PSK_LEN,
				   k_info, sizeof(k_info) - 1U, out_auth_key,
				   BBP_BLE_AUTH_KEY_LEN);
}

bbp_ble_rc_t bbp_ble_compute_auth_proof(const uint8_t auth_key[BBP_BLE_AUTH_KEY_LEN],
					const uint8_t challenge[BBP_BLE_AUTH_CHALLENGE_LEN],
					const char *device_id,
					const uint8_t device_nonce[BBP_BLE_AUTH_NONCE_LEN],
					uint8_t out_proof[BBP_BLE_AUTH_PROOF_LEN])
{
	bb_hmac_ctx_t ctx;
	size_t dev_len;

	if (auth_key == NULL || challenge == NULL || device_id == NULL ||
	    device_nonce == NULL || out_proof == NULL) {
		return BBP_BLE_ERR_NULL;
	}
	dev_len = c99_strnlen(device_id, 65U);
	if (dev_len == 0U || dev_len > 64U) {
		return BBP_BLE_ERR_BAD_PAYLOAD;
	}
	hmac_init(&ctx, auth_key, BBP_BLE_AUTH_KEY_LEN);
	hmac_update(&ctx, challenge, BBP_BLE_AUTH_CHALLENGE_LEN);
	hmac_update(&ctx, (const uint8_t *)device_id, dev_len);
	hmac_update(&ctx, device_nonce, BBP_BLE_AUTH_NONCE_LEN);
	hmac_final(&ctx, out_proof);
	return BBP_BLE_OK;
}

bbp_ble_rc_t bbp_ble_compute_companion_confirm_proof(
	const uint8_t auth_key[BBP_BLE_AUTH_KEY_LEN],
	const uint8_t challenge[BBP_BLE_AUTH_CHALLENGE_LEN],
	const char *device_id,
	const uint8_t device_nonce[BBP_BLE_AUTH_NONCE_LEN],
	const uint8_t companion_nonce[BBP_BLE_AUTH_NONCE_LEN],
	uint8_t out_proof[BBP_BLE_AUTH_PROOF_LEN])
{
	static const uint8_t k_prefix[] = "client:";
	bb_hmac_ctx_t ctx;
	size_t dev_len;

	if (auth_key == NULL || challenge == NULL || device_id == NULL ||
	    device_nonce == NULL || companion_nonce == NULL || out_proof == NULL) {
		return BBP_BLE_ERR_NULL;
	}
	dev_len = c99_strnlen(device_id, 65U);
	if (dev_len == 0U || dev_len > 64U) {
		return BBP_BLE_ERR_BAD_PAYLOAD;
	}
	hmac_init(&ctx, auth_key, BBP_BLE_AUTH_KEY_LEN);
	hmac_update(&ctx, k_prefix, sizeof(k_prefix) - 1U);
	hmac_update(&ctx, challenge, BBP_BLE_AUTH_CHALLENGE_LEN);
	hmac_update(&ctx, (const uint8_t *)device_id, dev_len);
	hmac_update(&ctx, device_nonce, BBP_BLE_AUTH_NONCE_LEN);
	hmac_update(&ctx, companion_nonce, BBP_BLE_AUTH_NONCE_LEN);
	hmac_final(&ctx, out_proof);
	return BBP_BLE_OK;
}

bbp_ble_rc_t bbp_ble_derive_seal_keys(const uint8_t psk[BBP_BLE_AUTH_PSK_LEN],
				      const uint8_t challenge[BBP_BLE_AUTH_CHALLENGE_LEN],
				      const uint8_t device_nonce[BBP_BLE_AUTH_NONCE_LEN],
				      const uint8_t companion_nonce[BBP_BLE_AUTH_NONCE_LEN],
				      const char *device_id,
				      uint8_t out_enc_key[BBP_BLE_SEAL_KEY_LEN],
				      uint8_t out_mac_key[BBP_BLE_SEAL_KEY_LEN])
{
	static const uint8_t k_salt[] = "botbod-ble-seal-v1-salt";
	static const uint8_t k_prefix[] = "bb-ble-seal-v1:";
	uint8_t info_buf[128];
	uint8_t material[64];
	size_t dev_len;
	size_t pos = 0U;
	bbp_ble_rc_t rc;

	if (psk == NULL || challenge == NULL || device_nonce == NULL ||
	    companion_nonce == NULL || device_id == NULL ||
	    out_enc_key == NULL || out_mac_key == NULL) {
		return BBP_BLE_ERR_NULL;
	}
	dev_len = c99_strnlen(device_id, 65U);
	if (dev_len == 0U || dev_len > 64U) {
		return BBP_BLE_ERR_BAD_PAYLOAD;
	}
	memcpy(info_buf + pos, k_prefix, sizeof(k_prefix) - 1U);
	pos += sizeof(k_prefix) - 1U;
	memcpy(info_buf + pos, challenge, BBP_BLE_AUTH_CHALLENGE_LEN);
	pos += BBP_BLE_AUTH_CHALLENGE_LEN;
	memcpy(info_buf + pos, device_nonce, BBP_BLE_AUTH_NONCE_LEN);
	pos += BBP_BLE_AUTH_NONCE_LEN;
	memcpy(info_buf + pos, companion_nonce, BBP_BLE_AUTH_NONCE_LEN);
	pos += BBP_BLE_AUTH_NONCE_LEN;
	memcpy(info_buf + pos, device_id, dev_len);
	pos += dev_len;

	rc = bbp_ble_hkdf_sha256(k_salt, sizeof(k_salt) - 1U, psk, BBP_BLE_AUTH_PSK_LEN,
				 info_buf, pos, material, sizeof(material));
	if (rc == BBP_BLE_OK) {
		memcpy(out_enc_key, material, BBP_BLE_SEAL_KEY_LEN);
		memcpy(out_mac_key, material + BBP_BLE_SEAL_KEY_LEN, BBP_BLE_SEAL_KEY_LEN);
	}
	bbp_ble_secure_zero(info_buf, sizeof(info_buf));
	bbp_ble_secure_zero(material, sizeof(material));
	return rc;
}

static void seal_xor_keystream(const uint8_t enc_key[BBP_BLE_SEAL_KEY_LEN],
			       const uint8_t iv[BBP_BLE_SEAL_IV_LEN],
			       const uint8_t *in_buf,
			       uint8_t *out_buf,
			       size_t len)
{
	static const uint8_t k_stream_label[] = "bb-ble-seal-stream-v1:";
	uint8_t msg[sizeof(k_stream_label) - 1U + BBP_BLE_SEAL_IV_LEN + 4U];
	uint8_t ks[32];
	size_t offset = 0U;
	uint32_t block_idx = 0U;

	memcpy(msg, k_stream_label, sizeof(k_stream_label) - 1U);
	memcpy(msg + sizeof(k_stream_label) - 1U, iv, BBP_BLE_SEAL_IV_LEN);

	while (offset < len) {
		size_t i;
		size_t take = len - offset;

		if (take > 32U) {
			take = 32U;
		}
		put_be32(msg + sizeof(k_stream_label) - 1U + BBP_BLE_SEAL_IV_LEN, block_idx);
		bbp_ble_hmac_sha256(enc_key, BBP_BLE_SEAL_KEY_LEN, msg, sizeof(msg), ks);
		for (i = 0U; i < take; ++i) {
			out_buf[offset + i] = (uint8_t)(in_buf[offset + i] ^ ks[i]);
		}
		offset += take;
		block_idx++;
	}
	bbp_ble_secure_zero(ks, sizeof(ks));
}

static void seal_compute_tag(const uint8_t mac_key[BBP_BLE_SEAL_KEY_LEN],
			     const uint8_t iv[BBP_BLE_SEAL_IV_LEN],
			     const uint8_t *aad,
			     size_t aad_len,
			     const uint8_t *ct,
			     size_t ct_len,
			     uint8_t out_tag[BBP_BLE_SEAL_TAG_LEN])
{
	static const uint8_t k_tag_label[] = "bb-ble-seal-tag-v1:";
	uint8_t len_be[4];
	uint8_t full_mac[32];
	bb_hmac_ctx_t ctx;

	hmac_init(&ctx, mac_key, BBP_BLE_SEAL_KEY_LEN);
	hmac_update(&ctx, k_tag_label, sizeof(k_tag_label) - 1U);
	hmac_update(&ctx, iv, BBP_BLE_SEAL_IV_LEN);
	put_be32(len_be, (uint32_t)aad_len);
	hmac_update(&ctx, len_be, sizeof(len_be));
	hmac_update(&ctx, aad, aad_len);
	put_be32(len_be, (uint32_t)ct_len);
	hmac_update(&ctx, len_be, sizeof(len_be));
	hmac_update(&ctx, ct, ct_len);
	hmac_final(&ctx, full_mac);
	memcpy(out_tag, full_mac, BBP_BLE_SEAL_TAG_LEN);
	bbp_ble_secure_zero(full_mac, sizeof(full_mac));
}

bbp_ble_rc_t bbp_ble_seal_payload(const uint8_t enc_key[BBP_BLE_SEAL_KEY_LEN],
				  const uint8_t mac_key[BBP_BLE_SEAL_KEY_LEN],
				  const char *device_id,
				  const uint8_t header[BBP_BLE_HEADER_LEN],
				  uint32_t direction,
				  uint64_t seq,
				  const uint8_t *plaintext,
				  size_t plaintext_len,
				  uint8_t *out_sealed,
				  size_t out_cap,
				  size_t *out_len)
{
	uint8_t iv[BBP_BLE_SEAL_IV_LEN];
	uint8_t aad[64 + 1 + BBP_BLE_HEADER_LEN];
	size_t dev_len;
	size_t aad_len;

	if (enc_key == NULL || mac_key == NULL || device_id == NULL ||
	    header == NULL || out_sealed == NULL || out_len == NULL) {
		return BBP_BLE_ERR_NULL;
	}
	if (plaintext_len > 0U && plaintext == NULL) {
		return BBP_BLE_ERR_NULL;
	}
	dev_len = c99_strnlen(device_id, 65U);
	if (dev_len == 0U || dev_len > 64U) {
		return BBP_BLE_ERR_BAD_PAYLOAD;
	}
	if (plaintext_len + BBP_BLE_SEAL_TAG_LEN > out_cap) {
		return BBP_BLE_ERR_BUF_SMALL;
	}

	put_be32(iv, direction);
	put_be64(iv + 4, seq);
	memcpy(aad, device_id, dev_len);
	aad[dev_len] = (uint8_t)':';
	memcpy(aad + dev_len + 1U, header, BBP_BLE_HEADER_LEN);
	aad_len = dev_len + 1U + BBP_BLE_HEADER_LEN;

	if (plaintext_len > 0U) {
		seal_xor_keystream(enc_key, iv, plaintext, out_sealed, plaintext_len);
	}
	seal_compute_tag(mac_key, iv, aad, aad_len, out_sealed, plaintext_len,
			 out_sealed + plaintext_len);
	*out_len = plaintext_len + BBP_BLE_SEAL_TAG_LEN;
	return BBP_BLE_OK;
}

bbp_ble_rc_t bbp_ble_unseal_payload(const uint8_t enc_key[BBP_BLE_SEAL_KEY_LEN],
				    const uint8_t mac_key[BBP_BLE_SEAL_KEY_LEN],
				    const char *device_id,
				    const uint8_t header[BBP_BLE_HEADER_LEN],
				    uint32_t direction,
				    uint64_t seq,
				    const uint8_t *sealed,
				    size_t sealed_len,
				    uint8_t *out_plain,
				    size_t out_cap,
				    size_t *out_len)
{
	uint8_t iv[BBP_BLE_SEAL_IV_LEN];
	uint8_t aad[64 + 1 + BBP_BLE_HEADER_LEN];
	uint8_t want_tag[BBP_BLE_SEAL_TAG_LEN];
	size_t dev_len;
	size_t aad_len;
	size_t ct_len;

	if (enc_key == NULL || mac_key == NULL || device_id == NULL ||
	    header == NULL || sealed == NULL || out_plain == NULL || out_len == NULL) {
		return BBP_BLE_ERR_NULL;
	}
	if (sealed_len < BBP_BLE_SEAL_TAG_LEN) {
		return BBP_BLE_ERR_TOO_SHORT;
	}
	dev_len = c99_strnlen(device_id, 65U);
	if (dev_len == 0U || dev_len > 64U) {
		return BBP_BLE_ERR_BAD_PAYLOAD;
	}
	ct_len = sealed_len - BBP_BLE_SEAL_TAG_LEN;
	if (ct_len > out_cap) {
		return BBP_BLE_ERR_BUF_SMALL;
	}

	put_be32(iv, direction);
	put_be64(iv + 4, seq);
	memcpy(aad, device_id, dev_len);
	aad[dev_len] = (uint8_t)':';
	memcpy(aad + dev_len + 1U, header, BBP_BLE_HEADER_LEN);
	aad_len = dev_len + 1U + BBP_BLE_HEADER_LEN;

	seal_compute_tag(mac_key, iv, aad, aad_len, sealed, ct_len, want_tag);
	if (!bbp_ble_ct_equal(want_tag, sealed + ct_len, BBP_BLE_SEAL_TAG_LEN)) {
		bbp_ble_secure_zero(want_tag, sizeof(want_tag));
		return BBP_BLE_ERR_AUTH_FAIL;
	}
	bbp_ble_secure_zero(want_tag, sizeof(want_tag));

	if (ct_len > 0U) {
		seal_xor_keystream(enc_key, iv, sealed, out_plain, ct_len);
	}
	*out_len = ct_len;
	return BBP_BLE_OK;
}

bbp_ble_rc_t bbp_ble_sealer_init(bbp_ble_sealer_t *sealer,
				 const uint8_t psk[BBP_BLE_AUTH_PSK_LEN],
				 const char *device_id,
				 const uint8_t challenge[BBP_BLE_AUTH_CHALLENGE_LEN],
				 const uint8_t device_nonce[BBP_BLE_AUTH_NONCE_LEN],
				 const uint8_t companion_nonce[BBP_BLE_AUTH_NONCE_LEN],
				 uint32_t tx_direction,
				 uint32_t rx_direction)
{
	size_t dev_len;
	bbp_ble_rc_t rc;

	if (sealer == NULL || psk == NULL || device_id == NULL) {
		return BBP_BLE_ERR_NULL;
	}
	if (tx_direction == rx_direction) {
		return BBP_BLE_ERR_BAD_PAYLOAD;
	}
	dev_len = c99_strnlen(device_id, sizeof(sealer->device_id));
	if (dev_len == 0U || dev_len >= sizeof(sealer->device_id)) {
		return BBP_BLE_ERR_BAD_PAYLOAD;
	}
	bbp_ble_sealer_reset(sealer);
	rc = bbp_ble_derive_seal_keys(psk, challenge, device_nonce, companion_nonce, device_id,
				      sealer->enc_key, sealer->mac_key);
	if (rc != BBP_BLE_OK) {
		return rc;
	}
	memcpy(sealer->device_id, device_id, dev_len);
	sealer->device_id[dev_len] = '\0';
	sealer->tx_direction = tx_direction;
	sealer->rx_direction = rx_direction;
	sealer->tx_seq = 0ULL;
	sealer->rx_seq = 0ULL;
	sealer->initialized = true;
	return BBP_BLE_OK;
}

void bbp_ble_sealer_reset(bbp_ble_sealer_t *sealer)
{
	if (sealer != NULL) {
		bbp_ble_secure_zero(sealer, sizeof(*sealer));
	}
}

bbp_ble_rc_t bbp_ble_sealer_seal_raw_frame(bbp_ble_sealer_t *sealer,
					   const uint8_t *plain_frame,
					   size_t plain_frame_len,
					   uint8_t *out_sealed_frame,
					   size_t out_cap,
					   size_t *out_len)
{
	bbp_ble_frame_t frame;
	uint8_t sealed_hdr[BBP_BLE_HEADER_LEN];
	uint8_t sealed_payload[BBP_BLE_MAX_PAYLOAD_LEN];
	size_t sealed_payload_len = 0U;
	bbp_ble_rc_t rc;

	if (sealer == NULL || !sealer->initialized || plain_frame == NULL ||
	    out_sealed_frame == NULL || out_len == NULL) {
		return BBP_BLE_ERR_NULL;
	}
	rc = bbp_ble_decode_frame(plain_frame, plain_frame_len, &frame);
	if (rc != BBP_BLE_OK) {
		return rc;
	}
	if ((frame.flags & BBP_BLE_FLAG_ENCRYPTED) != 0U) {
		return BBP_BLE_ERR_BAD_PAYLOAD;
	}
	if (frame.payload_len + BBP_BLE_SEAL_TAG_LEN > BBP_BLE_MAX_PAYLOAD_LEN) {
		return BBP_BLE_ERR_TOO_LONG;
	}

	sealed_hdr[0] = BBP_BLE_MAGIC_0;
	sealed_hdr[1] = BBP_BLE_MAGIC_1;
	sealed_hdr[2] = (uint8_t)((BBP_BLE_VERSION << 4) | ((uint8_t)frame.frame_type & 0x0FU));
	sealed_hdr[3] = (uint8_t)(frame.flags | BBP_BLE_FLAG_ENCRYPTED);

	rc = bbp_ble_seal_payload(sealer->enc_key, sealer->mac_key, sealer->device_id,
				  sealed_hdr, sealer->tx_direction, sealer->tx_seq,
				  frame.payload, frame.payload_len,
				  sealed_payload, sizeof(sealed_payload), &sealed_payload_len);
	if (rc != BBP_BLE_OK) {
		return rc;
	}
	rc = bbp_ble_encode_frame(frame.frame_type, sealed_hdr[3],
				  sealed_payload, sealed_payload_len,
				  out_sealed_frame, out_cap, out_len);
	if (rc == BBP_BLE_OK) {
		sealer->tx_seq++;
	}
	return rc;
}

bbp_ble_rc_t bbp_ble_sealer_unseal_frame(bbp_ble_sealer_t *sealer,
					 const uint8_t *sealed_frame,
					 size_t sealed_frame_len,
					 uint8_t *out_plain_frame,
					 size_t out_cap,
					 size_t *out_len)
{
	bbp_ble_frame_t frame;
	uint8_t plain_payload[BBP_BLE_MAX_PAYLOAD_LEN];
	size_t plain_payload_len = 0U;
	bbp_ble_rc_t rc;

	if (sealer == NULL || !sealer->initialized || sealed_frame == NULL ||
	    out_plain_frame == NULL || out_len == NULL) {
		return BBP_BLE_ERR_NULL;
	}
	rc = bbp_ble_decode_frame(sealed_frame, sealed_frame_len, &frame);
	if (rc != BBP_BLE_OK) {
		return rc;
	}
	if ((frame.flags & BBP_BLE_FLAG_ENCRYPTED) == 0U) {
		return BBP_BLE_ERR_AUTH_FAIL;
	}

	rc = bbp_ble_unseal_payload(sealer->enc_key, sealer->mac_key, sealer->device_id,
				    sealed_frame, sealer->rx_direction, sealer->rx_seq,
				    frame.payload, frame.payload_len,
				    plain_payload, sizeof(plain_payload), &plain_payload_len);
	if (rc != BBP_BLE_OK) {
		return rc;
	}
	rc = bbp_ble_encode_frame(frame.frame_type,
				  (uint8_t)(frame.flags & (uint8_t)(~BBP_BLE_FLAG_ENCRYPTED)),
				  plain_payload, plain_payload_len,
				  out_plain_frame, out_cap, out_len);
	if (rc == BBP_BLE_OK) {
		sealer->rx_seq++;
	}
	return rc;
}
