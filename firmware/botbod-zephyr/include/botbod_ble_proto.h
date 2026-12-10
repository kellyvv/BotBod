/*
 * Copyright (c) 2026 BotBod Contributors
 *
 * SPDX-License-Identifier: Apache-2.0
 */

#ifndef BOTBOD_BLE_PROTO_H_
#define BOTBOD_BLE_PROTO_H_

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

/* BBP-BLE/1.0 自主广播前缀与 128 位 GATT UUID 常量 */
#define BOTBOD_BLE_ADV_PREFIX "BotBod-"
#define BOTBOD_BLE_SERVICE_UUID "bb010001-426f-7442-6f64-000000000001"
#define BOTBOD_BLE_CONTROL_UUID "bb010002-426f-7442-6f64-000000000001"
#define BOTBOD_BLE_DATA_UUID "bb010003-426f-7442-6f64-000000000001"
#define BOTBOD_BLE_CONSOLE_UUID "bb010004-426f-7442-6f64-000000000001"

/* BBP-BLE/1.0 帧头魔数、版本与包长硬边界（适配 ATT MTU 247） */
#define BBP_BLE_MAGIC_0 ((uint8_t)0x42U) /* 'B' */
#define BBP_BLE_MAGIC_1 ((uint8_t)0x42U) /* 'B' */
#define BBP_BLE_VERSION ((uint8_t)1U)
#define BBP_BLE_HEADER_LEN ((size_t)4U)
#define BBP_BLE_MAX_FRAME_LEN ((size_t)244U)
#define BBP_BLE_MAX_PAYLOAD_LEN ((size_t)240U)

/* 标志位定义（bit3..7 保留必须为 0） */
#define BBP_BLE_FLAG_END_OF_STREAM ((uint8_t)(1U << 0))
#define BBP_BLE_FLAG_ENCRYPTED ((uint8_t)(1U << 1))
#define BBP_BLE_FLAG_OFFLINE_REPLAY ((uint8_t)(1U << 2))
#define BBP_BLE_FLAG_RESERVED_MASK ((uint8_t)0xF8U)

/* 状态与审批/队列/错误等载荷边界常量 */
#define BBP_BLE_STATUS_PAYLOAD_LEN ((size_t)10U)
#define BBP_BLE_AUDIO_SEQ_LEN ((size_t)2U)
#define BBP_BLE_MAX_AUDIO_DATA_LEN (BBP_BLE_MAX_PAYLOAD_LEN - BBP_BLE_AUDIO_SEQ_LEN)
#define BBP_BLE_APPROVAL_ID_MAX ((size_t)64U)
#define BBP_BLE_APPROVAL_SUMMARY_MAX ((size_t)160U)
#define BBP_BLE_BOT_ID_MAX ((size_t)64U)
#define BBP_BLE_ERROR_DETAIL_MAX ((size_t)128U)

/* 密码学与认证/会话密封常量（严格对齐 spec/bbp-ble/v1/README.md） */
#define BBP_BLE_AUTH_PSK_LEN ((size_t)32U)
#define BBP_BLE_AUTH_KEY_LEN ((size_t)32U)
#define BBP_BLE_AUTH_CHALLENGE_LEN ((size_t)16U)
#define BBP_BLE_AUTH_NONCE_LEN ((size_t)8U)
#define BBP_BLE_AUTH_PROOF_LEN ((size_t)32U)
#define BBP_BLE_SEAL_KEY_LEN ((size_t)32U)
#define BBP_BLE_SEAL_IV_LEN ((size_t)12U)
#define BBP_BLE_SEAL_TAG_LEN ((size_t)16U)
#define BBP_BLE_SEAL_DIR_COMPANION_TO_PENDANT ((uint32_t)1U)
#define BBP_BLE_SEAL_DIR_PENDANT_TO_COMPANION ((uint32_t)2U)

/* 编解码返回码 */
typedef enum {
	BBP_BLE_OK = 0,
	BBP_BLE_ERR_NULL = -1,
	BBP_BLE_ERR_TOO_SHORT = -2,
	BBP_BLE_ERR_TOO_LONG = -3,
	BBP_BLE_ERR_BAD_MAGIC = -4,
	BBP_BLE_ERR_BAD_VERSION = -5,
	BBP_BLE_ERR_BAD_TYPE = -6,
	BBP_BLE_ERR_RESERVED_FLAGS = -7,
	BBP_BLE_ERR_BAD_PAYLOAD = -8,
	BBP_BLE_ERR_BUF_SMALL = -9,
	BBP_BLE_ERR_AUTH_FAIL = -10,
} bbp_ble_rc_t;

/* BBP-BLE/1.0 十种合法帧类型枚举（低 4 位） */
typedef enum {
	BBP_BLE_FRAME_PING = 0x01U,
	BBP_BLE_FRAME_STATUS = 0x02U,
	BBP_BLE_FRAME_AUTH_CHALLENGE = 0x03U,
	BBP_BLE_FRAME_AUTH_PROOF = 0x04U,
	BBP_BLE_FRAME_GESTURE = 0x05U,
	BBP_BLE_FRAME_APPROVAL_PROMPT = 0x06U,
	BBP_BLE_FRAME_AUDIO_CHUNK = 0x07U,
	BBP_BLE_FRAME_QUEUE_ACK = 0x08U,
	BBP_BLE_FRAME_BOT_SWITCH = 0x09U,
	BBP_BLE_FRAME_ERROR = 0x0AU,
} bbp_ble_frame_type_t;

/* BBP-BLE/1.0 七种物理按键与手势事件枚举 */
typedef enum {
	BBP_BLE_GESTURE_PTT_PRESS = 0x01U,
	BBP_BLE_GESTURE_PTT_RELEASE = 0x02U,
	BBP_BLE_GESTURE_DOUBLE_PRESS = 0x03U,
	BBP_BLE_GESTURE_LONG_PRESS = 0x04U,
	BBP_BLE_GESTURE_APPROVAL_APPROVE = 0x05U,
	BBP_BLE_GESTURE_APPROVAL_DENY = 0x06U,
	BBP_BLE_GESTURE_BOT_NEXT = 0x07U,
} bbp_ble_gesture_t;

/* 队列确认帧操作码 */
typedef enum {
	BBP_BLE_QUEUE_OP_QUERY_STATUS = 0x01U,
	BBP_BLE_QUEUE_OP_FETCH_SEGMENT = 0x02U,
	BBP_BLE_QUEUE_OP_ACK_CLEAR = 0x03U,
	BBP_BLE_QUEUE_OP_SEGMENT_META = 0x04U,
} bbp_ble_queue_op_t;

/* 智能体切换帧动作码 */
typedef enum {
	BBP_BLE_BOT_ACTION_REQUEST = 0x01U,
	BBP_BLE_BOT_ACTION_RESULT_OK = 0x02U,
	BBP_BLE_BOT_ACTION_RESULT_ERR = 0x03U,
	BBP_BLE_BOT_ACTION_NEXT = 0x04U,
	BBP_BLE_BOT_ACTION_PREV = 0x05U,
} bbp_ble_bot_action_t;

/* 结构化协议错误码 */
typedef enum {
	BBP_BLE_PROTO_ERR_UNSUPPORTED = 1U,
	BBP_BLE_PROTO_ERR_INVALID_LENGTH = 2U,
	BBP_BLE_PROTO_ERR_INVALID_VALUE = 3U,
	BBP_BLE_PROTO_ERR_BUSY = 4U,
	BBP_BLE_PROTO_ERR_NOT_PROVISIONED = 5U,
	BBP_BLE_PROTO_ERR_AUTH_REQUIRED = 6U,
	BBP_BLE_PROTO_ERR_INSECURE = 7U,
	BBP_BLE_PROTO_ERR_RECOVERY_MODE = 8U,
	BBP_BLE_PROTO_ERR_AUTH_REJECTED = 9U,
	BBP_BLE_PROTO_ERR_APPROVAL_EXPIRED = 10U,
} bbp_ble_proto_error_t;

/* 状态帧标志位 */
#define BBP_BLE_STATUS_FLAG_RECOVERY ((uint8_t)(1U << 0))
#define BBP_BLE_STATUS_FLAG_AUTHENTICATED ((uint8_t)(1U << 1))
#define BBP_BLE_STATUS_FLAG_RESET_ALLOWED ((uint8_t)(1U << 2))

/* 通用帧视图（零拷贝引用原始载荷指针） */
typedef struct {
	uint8_t version;
	bbp_ble_frame_type_t frame_type;
	uint8_t flags;
	const uint8_t *payload;
	size_t payload_len;
} bbp_ble_frame_t;

/* 状态帧载荷结构 */
typedef struct {
	uint8_t battery_pct;
	uint8_t fw_major;
	uint8_t fw_minor;
	uint8_t fw_patch;
	uint16_t offline_segments;
	uint8_t mode;
	uint8_t error_code;
	uint8_t active_bot;
	uint8_t status_flags;
} bbp_ble_status_t;

/* 手势帧载荷结构 */
typedef struct {
	bbp_ble_gesture_t gesture;
	bool has_button_index;
	uint8_t button_index;
} bbp_ble_gesture_payload_t;

/* 音频分片帧载荷结构 */
typedef struct {
	uint16_t seq;
	const uint8_t *audio_data;
	size_t audio_len;
} bbp_ble_audio_chunk_t;

/* 待审批提示载荷结构 */
typedef struct {
	char approval_id[BBP_BLE_APPROVAL_ID_MAX + 1U];
	char summary[BBP_BLE_APPROVAL_SUMMARY_MAX + 1U];
	uint16_t ttl_seconds;
	uint8_t risk_level;
} bbp_ble_approval_prompt_t;

/* 队列确认与离线段元数据载荷结构 */
typedef struct {
	uint16_t segment_id;
	uint8_t codec;
	uint16_t sample_rate_hz;
	uint8_t channels;
	uint16_t frame_bytes;
	uint16_t frame_duration_us;
	uint32_t total_bytes;
	uint64_t start_unix_ms;
} bbp_ble_segment_info_t;

typedef struct {
	bbp_ble_queue_op_t op;
	uint16_t segment_id;
	bool has_segment_info;
	bbp_ble_segment_info_t segment_info;
} bbp_ble_queue_ack_t;

/* 双向设备认证挑战与证明载荷结构 */
typedef struct {
	uint8_t challenge[BBP_BLE_AUTH_CHALLENGE_LEN];
	uint64_t timestamp_ms;
} bbp_ble_auth_challenge_t;

typedef struct {
	uint8_t nonce[BBP_BLE_AUTH_NONCE_LEN];
	uint8_t proof[BBP_BLE_AUTH_PROOF_LEN];
	bool is_companion_confirm;
} bbp_ble_auth_proof_t;

/* 有状态单调序号会话密封器（零堆分配） */
typedef struct {
	bool initialized;
	char device_id[65];
	uint8_t enc_key[BBP_BLE_SEAL_KEY_LEN];
	uint8_t mac_key[BBP_BLE_SEAL_KEY_LEN];
	uint32_t tx_direction;
	uint32_t rx_direction;
	uint64_t tx_seq;
	uint64_t rx_seq;
} bbp_ble_sealer_t;

/* 切换智能体载荷结构 */
typedef struct {
	bbp_ble_bot_action_t action;
	uint8_t bot_index;
	char bot_id[BBP_BLE_BOT_ID_MAX + 1U];
} bbp_ble_bot_switch_t;

/* 结构化错误回执载荷结构 */
typedef struct {
	uint8_t origin_frame_type;
	uint16_t error_code;
	char detail[BBP_BLE_ERROR_DETAIL_MAX + 1U];
} bbp_ble_error_payload_t;

/* 基础帧头校验与名称辅助函数 */
bool bbp_ble_is_valid_frame_type(uint8_t raw_type);
bool bbp_ble_is_valid_gesture(uint8_t raw_gesture);
const char *bbp_ble_frame_type_name(bbp_ble_frame_type_t frame_type);
const char *bbp_ble_gesture_name(bbp_ble_gesture_t gesture);

/* 通用 4 字节定长网络序帧编解码 */
bbp_ble_rc_t bbp_ble_encode_frame(bbp_ble_frame_type_t frame_type, uint8_t flags,
				  const uint8_t *payload, size_t payload_len,
				  uint8_t *out, size_t out_cap, size_t *out_len);
bbp_ble_rc_t bbp_ble_decode_frame(const uint8_t *raw, size_t raw_len,
				  bbp_ble_frame_t *out_frame);

/* 手势帧编解码 */
bbp_ble_rc_t bbp_ble_encode_gesture(bbp_ble_gesture_t gesture, bool has_button_index,
				    uint8_t button_index, uint8_t flags,
				    uint8_t *out, size_t out_cap, size_t *out_len);
bbp_ble_rc_t bbp_ble_decode_gesture(const bbp_ble_frame_t *frame,
				    bbp_ble_gesture_payload_t *out_gesture);

/* 音频分片帧编解码 */
bbp_ble_rc_t bbp_ble_encode_audio_chunk(uint16_t seq, const uint8_t *audio_data,
					size_t audio_len, uint8_t flags,
					uint8_t *out, size_t out_cap, size_t *out_len);
bbp_ble_rc_t bbp_ble_decode_audio_chunk(const bbp_ble_frame_t *frame,
					bbp_ble_audio_chunk_t *out_chunk);

/* 状态帧编解码 */
bbp_ble_rc_t bbp_ble_encode_status(const bbp_ble_status_t *status, uint8_t flags,
				   uint8_t *out, size_t out_cap, size_t *out_len);
bbp_ble_rc_t bbp_ble_decode_status(const bbp_ble_frame_t *frame,
				   bbp_ble_status_t *out_status);

/* 待审批提示帧编解码 */
bbp_ble_rc_t bbp_ble_encode_approval_prompt(const bbp_ble_approval_prompt_t *prompt,
					    uint8_t flags, uint8_t *out, size_t out_cap,
					    size_t *out_len);
bbp_ble_rc_t bbp_ble_decode_approval_prompt(const bbp_ble_frame_t *frame,
					    bbp_ble_approval_prompt_t *out_prompt);

/* 离线队列确认帧编解码 */
bbp_ble_rc_t bbp_ble_encode_queue_ack(const bbp_ble_queue_ack_t *ack, uint8_t flags,
				      uint8_t *out, size_t out_cap, size_t *out_len);
bbp_ble_rc_t bbp_ble_decode_queue_ack(const bbp_ble_frame_t *frame,
				      bbp_ble_queue_ack_t *out_ack);

/* 智能体切换帧编解码 */
bbp_ble_rc_t bbp_ble_encode_bot_switch(const bbp_ble_bot_switch_t *sw, uint8_t flags,
				       uint8_t *out, size_t out_cap, size_t *out_len);
bbp_ble_rc_t bbp_ble_decode_bot_switch(const bbp_ble_frame_t *frame,
				       bbp_ble_bot_switch_t *out_sw);

/* 结构化错误帧编解码 */
bbp_ble_rc_t bbp_ble_encode_error(const bbp_ble_error_payload_t *err, uint8_t flags,
				  uint8_t *out, size_t out_cap, size_t *out_len);
bbp_ble_rc_t bbp_ble_decode_error(const bbp_ble_frame_t *frame,
				  bbp_ble_error_payload_t *out_err);

/* 双向认证挑战与证明帧编解码 */
bbp_ble_rc_t bbp_ble_encode_auth_challenge(const bbp_ble_auth_challenge_t *ch, uint8_t flags,
					   uint8_t *out, size_t out_cap, size_t *out_len);
bbp_ble_rc_t bbp_ble_decode_auth_challenge(const bbp_ble_frame_t *frame,
					   bbp_ble_auth_challenge_t *out_ch);
bbp_ble_rc_t bbp_ble_encode_auth_proof(const bbp_ble_auth_proof_t *proof, uint8_t flags,
				       uint8_t *out, size_t out_cap, size_t *out_len);
bbp_ble_rc_t bbp_ble_decode_auth_proof(const bbp_ble_frame_t *frame,
				       bbp_ble_auth_proof_t *out_proof);

/* 纯 C99 零三方依赖 bb-ble-auth-v1 与 bb-ble-seal-v1 密码学原语 */
void bbp_ble_secure_zero(void *ptr, size_t len);
bool bbp_ble_ct_equal(const uint8_t *a, const uint8_t *b, size_t len);
void bbp_ble_sha256(const uint8_t *data, size_t len, uint8_t out_digest[32]);
void bbp_ble_hmac_sha256(const uint8_t *key, size_t key_len,
			 const uint8_t *data, size_t data_len,
			 uint8_t out_mac[32]);
bbp_ble_rc_t bbp_ble_hkdf_sha256(const uint8_t *salt, size_t salt_len,
				 const uint8_t *ikm, size_t ikm_len,
				 const uint8_t *info, size_t info_len,
				 uint8_t *out, size_t out_len);

bbp_ble_rc_t bbp_ble_derive_auth_key(const uint8_t psk[BBP_BLE_AUTH_PSK_LEN],
				     uint8_t out_auth_key[BBP_BLE_AUTH_KEY_LEN]);
bbp_ble_rc_t bbp_ble_compute_auth_proof(const uint8_t auth_key[BBP_BLE_AUTH_KEY_LEN],
					const uint8_t challenge[BBP_BLE_AUTH_CHALLENGE_LEN],
					const char *device_id,
					const uint8_t device_nonce[BBP_BLE_AUTH_NONCE_LEN],
					uint8_t out_proof[BBP_BLE_AUTH_PROOF_LEN]);
bbp_ble_rc_t bbp_ble_compute_companion_confirm_proof(
	const uint8_t auth_key[BBP_BLE_AUTH_KEY_LEN],
	const uint8_t challenge[BBP_BLE_AUTH_CHALLENGE_LEN],
	const char *device_id,
	const uint8_t device_nonce[BBP_BLE_AUTH_NONCE_LEN],
	const uint8_t companion_nonce[BBP_BLE_AUTH_NONCE_LEN],
	uint8_t out_proof[BBP_BLE_AUTH_PROOF_LEN]);

bbp_ble_rc_t bbp_ble_derive_seal_keys(const uint8_t psk[BBP_BLE_AUTH_PSK_LEN],
				      const uint8_t challenge[BBP_BLE_AUTH_CHALLENGE_LEN],
				      const uint8_t device_nonce[BBP_BLE_AUTH_NONCE_LEN],
				      const uint8_t companion_nonce[BBP_BLE_AUTH_NONCE_LEN],
				      const char *device_id,
				      uint8_t out_enc_key[BBP_BLE_SEAL_KEY_LEN],
				      uint8_t out_mac_key[BBP_BLE_SEAL_KEY_LEN]);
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
				  size_t *out_len);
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
				    size_t *out_len);

bbp_ble_rc_t bbp_ble_sealer_init(bbp_ble_sealer_t *sealer,
				 const uint8_t psk[BBP_BLE_AUTH_PSK_LEN],
				 const char *device_id,
				 const uint8_t challenge[BBP_BLE_AUTH_CHALLENGE_LEN],
				 const uint8_t device_nonce[BBP_BLE_AUTH_NONCE_LEN],
				 const uint8_t companion_nonce[BBP_BLE_AUTH_NONCE_LEN],
				 uint32_t tx_direction,
				 uint32_t rx_direction);
void bbp_ble_sealer_reset(bbp_ble_sealer_t *sealer);
bbp_ble_rc_t bbp_ble_sealer_seal_raw_frame(bbp_ble_sealer_t *sealer,
					   const uint8_t *plain_frame,
					   size_t plain_frame_len,
					   uint8_t *out_sealed_frame,
					   size_t out_cap,
					   size_t *out_len);
bbp_ble_rc_t bbp_ble_sealer_unseal_frame(bbp_ble_sealer_t *sealer,
					 const uint8_t *sealed_frame,
					 size_t sealed_frame_len,
					 uint8_t *out_plain_frame,
					 size_t out_cap,
					 size_t *out_len);

#endif /* BOTBOD_BLE_PROTO_H_ */
