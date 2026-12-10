#ifndef BBP_LITE_CLIENT_H
#define BBP_LITE_CLIENT_H

#include "bbp_audio.h"
#include "bbp_codec.h"
#include "bbp_queue.h"
#include "bbp_types.h"

#ifdef __cplusplus
extern "C" {
#endif

#ifndef BBP_CLIENT_NONCE_CACHE_SIZE
#define BBP_CLIENT_NONCE_CACHE_SIZE 16U
#endif

/* 轻终端会话、单调序号、审批防重放与离线重连协调状态 */
typedef struct {
    bbp_terminal_state_t state;
    bool online;
    uint64_t next_seq;
    char active_bot_id[BBP_BOT_ID_MAX_LEN + 1U];
    bbp_offline_queue_t queue;
    /* 近期已消费审批防重放环形记录 */
    char used_nonces[BBP_CLIENT_NONCE_CACHE_SIZE][BBP_NONCE_MAX_LEN * 4U + 1U];
    size_t nonce_write_idx;
    size_t nonce_count;
} bbp_client_ctx_t;

/* 初始化客户端上下文及内部离线队列 */
bbp_err_t bbp_client_init(bbp_client_ctx_t *ctx,
                          bbp_queue_item_t *slots,
                          size_t queue_capacity,
                          const char *initial_bot_id);

/* 切换联网/断网状态；从断网恢复联网时自动清除在途锁以便补传 */
bbp_err_t bbp_client_set_online(bbp_client_ctx_t *ctx, bool online);

/* 分配下一个会话内单调递增控制帧序号 */
bbp_err_t bbp_client_alloc_seq(bbp_client_ctx_t *ctx, uint64_t *out_seq);

/* 将通用信封编码后入队（常用于断网缓存或统一发送队列） */
bbp_err_t bbp_client_enqueue_envelope(bbp_client_ctx_t *ctx,
                                      const bbp_envelope_t *env,
                                      uint64_t now_ms,
                                      char *scratch_buf,
                                      size_t scratch_cap);

/* 构造并缓存 turn.start（离线态自动标记 offline_queued 与 queued_at_ms） */
bbp_err_t bbp_client_queue_turn_start(bbp_client_ctx_t *ctx,
                                      bbp_envelope_t *scratch_env,
                                      char *scratch_buf,
                                      size_t scratch_cap,
                                      const char *msg_id,
                                      const char *turn_id,
                                      bbp_modality_t modality,
                                      uint64_t now_ms);

/* 打包并入队二进制音频帧（离线态自动置位 offline_replay bit1） */
bbp_err_t bbp_client_queue_audio_frame(bbp_client_ctx_t *ctx,
                                       bbp_audio_header_t *hdr,
                                       const uint8_t *payload,
                                       uint8_t *scratch_frame,
                                       size_t scratch_cap,
                                       uint64_t now_ms);

/* 依据审批请求构造审批决策信封；若超时或重放 nonce_token，执行故障闭锁 */
bbp_err_t bbp_client_build_approval_decision(bbp_client_ctx_t *ctx,
                                             const bbp_approval_request_t *req,
                                             const char *msg_id,
                                             bbp_approval_decision_t requested_decision,
                                             bbp_decision_source_t source,
                                             uint64_t decided_at_ms,
                                             bbp_envelope_t *out_env);

/* 处理服务端下发的 turn.ack / bot.switch 等更新本地状态 */
bbp_err_t bbp_client_apply_inbound(bbp_client_ctx_t *ctx, const bbp_envelope_t *inbound_env);

#ifdef __cplusplus
}
#endif

#endif /* BBP_LITE_CLIENT_H */
