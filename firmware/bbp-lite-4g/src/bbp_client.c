#include "bbp_lite/bbp_client.h"

#include <string.h>

static bool is_nonce_used(const bbp_client_ctx_t *ctx, const char *nonce) {
    size_t i = 0U;
    for (i = 0U; i < ctx->nonce_count; i++) {
        if (strcmp(ctx->used_nonces[i], nonce) == 0) {
            return true;
        }
    }
    return false;
}

static void record_nonce_used(bbp_client_ctx_t *ctx, const char *nonce) {
    size_t len = strlen(nonce);
    if (len >= sizeof(ctx->used_nonces[0])) {
        return;
    }
    memcpy(ctx->used_nonces[ctx->nonce_write_idx], nonce, len + 1U);
    ctx->nonce_write_idx = (ctx->nonce_write_idx + 1U) % BBP_CLIENT_NONCE_CACHE_SIZE;
    if (ctx->nonce_count < BBP_CLIENT_NONCE_CACHE_SIZE) {
        ctx->nonce_count += 1U;
    }
}

bbp_err_t bbp_client_init(bbp_client_ctx_t *ctx,
                          bbp_queue_item_t *slots,
                          size_t queue_capacity,
                          const char *initial_bot_id) {
    bbp_err_t err = BBP_OK;

    if (ctx == NULL || slots == NULL || queue_capacity == 0U) {
        return BBP_ERR_INVALID_ARG;
    }
    if (initial_bot_id != NULL && !bbp_validate_bot_id(initial_bot_id)) {
        return BBP_ERR_SCHEMA_MISMATCH;
    }
    memset(ctx, 0, sizeof(*ctx));
    err = bbp_queue_init(&ctx->queue, slots, queue_capacity);
    if (err != BBP_OK) {
        return err;
    }
    ctx->state = BBP_STATE_IDLE;
    ctx->online = true;
    ctx->next_seq = 0U;

    if (initial_bot_id != NULL) {
        size_t blen = strlen(initial_bot_id);
        memcpy(ctx->active_bot_id, initial_bot_id, blen + 1U);
    }
    return BBP_OK;
}

bbp_err_t bbp_client_set_online(bbp_client_ctx_t *ctx, bool online) {
    if (ctx == NULL) {
        return BBP_ERR_INVALID_ARG;
    }
    ctx->online = online;
    if (online) {
        /* 重连时清除待确认锁定态，保证原队头不被丢失并可重新补传 */
        bbp_err_t err = bbp_queue_reset_in_flight(&ctx->queue);
        if (err != BBP_OK) {
            return err;
        }
        if (ctx->state == BBP_STATE_OFFLINE) {
            ctx->state = BBP_STATE_IDLE;
        }
    } else {
        ctx->state = BBP_STATE_OFFLINE;
    }
    return BBP_OK;
}

bbp_err_t bbp_client_alloc_seq(bbp_client_ctx_t *ctx, uint64_t *out_seq) {
    if (ctx == NULL || out_seq == NULL) {
        return BBP_ERR_INVALID_ARG;
    }
    *out_seq = ctx->next_seq;
    ctx->next_seq += 1ULL;
    return BBP_OK;
}

bbp_err_t bbp_client_enqueue_envelope(bbp_client_ctx_t *ctx,
                                      const bbp_envelope_t *env,
                                      uint64_t now_ms,
                                      char *scratch_buf,
                                      size_t scratch_cap) {
    size_t encoded_len = 0U;
    bbp_err_t err = BBP_OK;

    if (ctx == NULL || env == NULL || scratch_buf == NULL || scratch_cap == 0U) {
        return BBP_ERR_INVALID_ARG;
    }

    err = bbp_envelope_encode(env, scratch_buf, scratch_cap, &encoded_len);
    if (err != BBP_OK) {
        return err;
    }

    return bbp_queue_enqueue(&ctx->queue,
                             (const uint8_t *)scratch_buf,
                             encoded_len,
                             now_ms,
                             (uint32_t)(env->seq & 0xFFFFFFFFULL),
                             false);
}

bbp_err_t bbp_client_queue_turn_start(bbp_client_ctx_t *ctx,
                                      bbp_envelope_t *scratch_env,
                                      char *scratch_buf,
                                      size_t scratch_cap,
                                      const char *msg_id,
                                      const char *turn_id,
                                      bbp_modality_t modality,
                                      uint64_t now_ms) {
    uint64_t seq = 0U;
    size_t msg_len = 0U;
    size_t turn_len = 0U;
    bbp_err_t err = BBP_OK;

    if (ctx == NULL || scratch_env == NULL || scratch_buf == NULL ||
        scratch_cap == 0U || msg_id == NULL || turn_id == NULL) {
        return BBP_ERR_INVALID_ARG;
    }

    msg_len = strlen(msg_id);
    turn_len = strlen(turn_id);
    if (msg_len >= sizeof(scratch_env->id) || turn_len >= sizeof(scratch_env->payload.turn_start.turn_id)) {
        return BBP_ERR_SCHEMA_MISMATCH;
    }

    bbp_envelope_init(scratch_env, BBP_MSG_TURN_START);
    seq = ctx->next_seq;
    memcpy(scratch_env->id, msg_id, msg_len + 1U);
    scratch_env->ts = now_ms;
    scratch_env->seq = seq;

    memcpy(scratch_env->payload.turn_start.turn_id, turn_id, turn_len + 1U);
    scratch_env->payload.turn_start.modality = modality;

    if (ctx->active_bot_id[0] != '\0') {
        size_t blen = strlen(ctx->active_bot_id);
        scratch_env->payload.turn_start.has_bot_id = true;
        memcpy(scratch_env->payload.turn_start.bot_id, ctx->active_bot_id, blen + 1U);
    }

    if (!ctx->online) {
        scratch_env->payload.turn_start.has_offline_queued = true;
        scratch_env->payload.turn_start.offline_queued = true;
        scratch_env->payload.turn_start.has_queued_at_ms = true;
        scratch_env->payload.turn_start.queued_at_ms = now_ms;
    }

    err = bbp_client_enqueue_envelope(ctx, scratch_env, now_ms, scratch_buf, scratch_cap);
    if (err == BBP_OK) {
        ctx->next_seq = seq + 1ULL;
    }
    return err;
}

bbp_err_t bbp_client_queue_audio_frame(bbp_client_ctx_t *ctx,
                                       bbp_audio_header_t *hdr,
                                       const uint8_t *payload,
                                       uint8_t *scratch_frame,
                                       size_t scratch_cap,
                                       uint64_t now_ms) {
    size_t frame_len = 0U;
    bbp_err_t err = BBP_OK;

    if (ctx == NULL || hdr == NULL || scratch_frame == NULL || scratch_cap == 0U) {
        return BBP_ERR_INVALID_ARG;
    }

    if (!ctx->online) {
        hdr->offline_replay = true;
    }

    err = bbp_audio_frame_pack(hdr, payload, scratch_frame, scratch_cap, &frame_len);
    if (err != BBP_OK) {
        return err;
    }

    return bbp_queue_enqueue(&ctx->queue,
                             scratch_frame,
                             frame_len,
                             now_ms,
                             hdr->seq,
                             true);
}

bbp_err_t bbp_client_build_approval_decision(bbp_client_ctx_t *ctx,
                                             const bbp_approval_request_t *req,
                                             const char *msg_id,
                                             bbp_approval_decision_t requested_decision,
                                             bbp_decision_source_t source,
                                             uint64_t decided_at_ms,
                                             bbp_envelope_t *out_env) {
    uint64_t seq = 0U;
    size_t msg_len = 0U;
    size_t nonce_len = 0U;
    bool fail_closed = false;
    bbp_err_t err = BBP_OK;

    if (ctx == NULL || req == NULL || msg_id == NULL || out_env == NULL) {
        return BBP_ERR_INVALID_ARG;
    }

    msg_len = strlen(msg_id);
    nonce_len = strlen(req->nonce_token);
    if (msg_len >= sizeof(out_env->id) ||
        nonce_len >= sizeof(out_env->payload.approval_decision.nonce_token)) {
        return BBP_ERR_SCHEMA_MISMATCH;
    }

    /* 超时、断网或重放 nonce_token 均执行故障闭锁 */
    if (decided_at_ms > req->expires_at_ms ||
        !ctx->online ||
        is_nonce_used(ctx, req->nonce_token)) {
        fail_closed = true;
    }

    bbp_envelope_init(out_env, BBP_MSG_APPROVAL_DECISION);
    seq = ctx->next_seq;
    memcpy(out_env->id, msg_id, msg_len + 1U);
    out_env->ts = decided_at_ms;
    out_env->seq = seq;

    memcpy(out_env->payload.approval_decision.approval_id, req->approval_id, BBP_UUID_STR_LEN + 1U);
    memcpy(out_env->payload.approval_decision.interaction_id, req->interaction_id, BBP_UUID_STR_LEN + 1U);
    memcpy(out_env->payload.approval_decision.nonce_token, req->nonce_token, nonce_len + 1U);
    out_env->payload.approval_decision.decided_at_ms = decided_at_ms;

    if (fail_closed) {
        out_env->payload.approval_decision.decision = BBP_DECISION_DENY;
        out_env->payload.approval_decision.source = BBP_SOURCE_TIMEOUT_FAIL_CLOSED;
    } else {
        out_env->payload.approval_decision.decision = requested_decision;
        out_env->payload.approval_decision.source = source;
    }

    err = bbp_envelope_validate(out_env);
    if (err == BBP_OK) {
        ctx->next_seq = seq + 1ULL;
        if (!fail_closed) {
            record_nonce_used(ctx, req->nonce_token);
        }
    }
    return err;
}

bbp_err_t bbp_client_apply_inbound(bbp_client_ctx_t *ctx, const bbp_envelope_t *inbound_env) {
    if (ctx == NULL || inbound_env == NULL) {
        return BBP_ERR_INVALID_ARG;
    }

    switch (inbound_env->type) {
    case BBP_MSG_TURN_ACK:
        ctx->state = inbound_env->payload.turn_ack.state;
        break;
    case BBP_MSG_TURN_DONE:
        ctx->state = (inbound_env->payload.turn_done.finish_reason == BBP_FINISH_ERROR)
                         ? BBP_STATE_ERROR
                         : BBP_STATE_IDLE;
        break;
    case BBP_MSG_APPROVAL_REQUEST:
        ctx->state = BBP_STATE_WAITING_APPROVAL;
        break;
    case BBP_MSG_BOT_SWITCH:
        if (inbound_env->payload.bot_switch.direction == BBP_SWITCH_RESULT &&
            inbound_env->payload.bot_switch.has_ok &&
            inbound_env->payload.bot_switch.ok &&
            inbound_env->payload.bot_switch.has_active_bot_id) {
            size_t blen = strlen(inbound_env->payload.bot_switch.active_bot_id);
            if (blen < sizeof(ctx->active_bot_id)) {
                memcpy(ctx->active_bot_id, inbound_env->payload.bot_switch.active_bot_id, blen + 1U);
            }
        }
        break;
    default:
        break;
    }
    return BBP_OK;
}
