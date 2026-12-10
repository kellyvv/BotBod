#include "bbp_lite/bbp_queue.h"

#include <string.h>

bbp_err_t bbp_queue_init(bbp_offline_queue_t *q, bbp_queue_item_t *slots, size_t capacity) {
    if (q == NULL || slots == NULL || capacity == 0U) {
        return BBP_ERR_INVALID_ARG;
    }

    memset(slots, 0, sizeof(bbp_queue_item_t) * capacity);
    q->slots = slots;
    q->capacity = capacity;
    q->head = 0U;
    q->tail = 0U;
    q->count = 0U;
    q->used_bytes = 0U;
    q->overflow_count = 0U;
    q->in_flight = false;

    return BBP_OK;
}

bbp_err_t bbp_queue_enqueue(bbp_offline_queue_t *q,
                            const uint8_t *data,
                            size_t len,
                            uint64_t queued_at_ms,
                            uint32_t seq,
                            bool is_binary) {
    bbp_queue_item_t *slot = NULL;

    if (q == NULL || q->slots == NULL || q->capacity == 0U || data == NULL || len == 0U) {
        return BBP_ERR_INVALID_ARG;
    }
    if (len > BBP_QUEUE_MAX_ITEM_BYTES) {
        return BBP_ERR_BUFFER_TOO_SMALL;
    }

    /* 满队列保护：严禁覆盖旧报文，精确拒绝并递增溢出计数器 */
    if (q->count >= q->capacity) {
        q->overflow_count += 1U;
        return BBP_ERR_QUEUE_FULL;
    }

    slot = &q->slots[q->tail];
    memcpy(slot->data, data, len);
    slot->len = len;
    slot->queued_at_ms = queued_at_ms;
    slot->seq = seq;
    slot->is_binary = is_binary;

    q->tail = (q->tail + 1U) % q->capacity;
    q->count += 1U;
    q->used_bytes += len;

    return BBP_OK;
}

bbp_err_t bbp_queue_peek_for_send(bbp_offline_queue_t *q, const bbp_queue_item_t **out_item) {
    if (q == NULL || out_item == NULL || q->slots == NULL || q->capacity == 0U) {
        return BBP_ERR_INVALID_ARG;
    }

    if (q->count == 0U) {
        *out_item = NULL;
        return BBP_ERR_QUEUE_EMPTY;
    }
    if (q->in_flight) {
        *out_item = &q->slots[q->head];
        return BBP_ERR_ALREADY_IN_FLIGHT;
    }

    q->in_flight = true;
    *out_item = &q->slots[q->head];
    return BBP_OK;
}

bbp_err_t bbp_queue_ack_head(bbp_offline_queue_t *q) {
    bbp_queue_item_t *slot = NULL;

    if (q == NULL || q->slots == NULL || q->capacity == 0U) {
        return BBP_ERR_INVALID_ARG;
    }
    if (q->count == 0U) {
        return BBP_ERR_QUEUE_EMPTY;
    }
    if (!q->in_flight) {
        return BBP_ERR_NOT_IN_FLIGHT;
    }

    slot = &q->slots[q->head];
    if (q->used_bytes >= slot->len) {
        q->used_bytes -= slot->len;
    } else {
        q->used_bytes = 0U;
    }
    memset(slot, 0, sizeof(*slot));

    q->head = (q->head + 1U) % q->capacity;
    q->count -= 1U;
    q->in_flight = false;

    return BBP_OK;
}

bbp_err_t bbp_queue_reset_in_flight(bbp_offline_queue_t *q) {
    if (q == NULL || q->slots == NULL || q->capacity == 0U) {
        return BBP_ERR_INVALID_ARG;
    }
    q->in_flight = false;
    return BBP_OK;
}
