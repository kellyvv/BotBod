/*
 * Copyright (c) BotBod Contributors
 * BotBod WebSocket 文本/二进制多片帧重组器（RFC 6455 分帧 + 传输缓冲分块双层重组）
 * 零堆分配，缓冲区由调用方注入（ESP32-S3 上置于 8 MB PSRAM，主机测试置于栈/堆）
 * SPDX-License-Identifier: Apache-2.0
 */

#include "botbod_core.h"

#include <string.h>

static void clear_state(botbod_ws_reasm_t *r) {
    r->msg_len = 0u;
    r->frame_base_offset = 0u;
    r->frame_expected_off = 0u;
    r->frame_payload_len = 0u;
    r->msg_opcode = 0u;
    r->frame_fin = false;
    r->in_message = false;
    r->in_frame = false;
    r->drop_until_fin = false;
}

bool botbod_ws_reasm_init(botbod_ws_reasm_t *r, uint8_t *buf, size_t cap) {
    if (!r || !buf || cap < 2u) {
        return false;
    }
    memset(r, 0, sizeof(*r));
    r->buf = buf;
    r->cap = cap;
    return true;
}

void botbod_ws_reasm_reset(botbod_ws_reasm_t *r) {
    if (!r) {
        return;
    }
    clear_state(r);
}

static botbod_ws_reasm_status_t enter_drop_or_reset(botbod_ws_reasm_t *r,
                                                    bool fin,
                                                    bool is_frame_end) {
    clear_state(r);
    if (!(fin && is_frame_end)) {
        r->drop_until_fin = true;
    }
    return BOTBOD_WS_REASM_DROPPED;
}

botbod_ws_reasm_status_t botbod_ws_reasm_feed(botbod_ws_reasm_t *r,
                                              uint8_t op_code,
                                              bool fin,
                                              int payload_len,
                                              int payload_offset,
                                              const uint8_t *data,
                                              int data_len,
                                              botbod_ws_reasm_msg_t *out_msg) {
    if (out_msg) {
        memset(out_msg, 0, sizeof(*out_msg));
    }
    if (!r || !r->buf || r->cap < 2u) {
        return BOTBOD_WS_REASM_IGNORED;
    }

    /* RFC 6455 控制帧（Close 0x08 / Ping 0x09 / Pong 0x0A）允许穿插在分片消息中间，不得破坏当前重组状态 */
    if (op_code >= 0x08u) {
        return BOTBOD_WS_REASM_IGNORED;
    }

    /* 仅处理续传(0x00)、文本(0x01)与二进制(0x02)数据帧 */
    if (op_code != 0x00u && op_code != 0x01u && op_code != 0x02u) {
        clear_state(r);
        return BOTBOD_WS_REASM_DROPPED;
    }

    /* 严格校验长度与偏移边界，防范负值或整数溢出 */
    if (payload_len < 0 || payload_offset < 0 || data_len < 0 ||
        (data_len > 0 && !data)) {
        clear_state(r);
        return BOTBOD_WS_REASM_DROPPED;
    }
    size_t u_payload_len = (size_t)payload_len;
    size_t u_payload_off = (size_t)payload_offset;
    size_t u_data_len = (size_t)data_len;
    if (u_payload_off > u_payload_len || u_data_len > u_payload_len - u_payload_off) {
        clear_state(r);
        return BOTBOD_WS_REASM_DROPPED;
    }

    bool is_frame_start = (u_payload_off == 0u);
    bool is_frame_end = (u_payload_off + u_data_len == u_payload_len);

    /* 若上一条超限或畸形消息仍在安全丢弃期内：
     * - 收到新的文本/二进制首帧时主动恢复，防止对端异常中断导致永久锁死；
     * - 否则静默丢弃剩余分块与续传帧，直至整条消息 fin 末块结束再复位。 */
    if (r->drop_until_fin) {
        if (is_frame_start && (op_code == 0x01u || op_code == 0x02u)) {
            clear_state(r);
        } else {
            if (fin && is_frame_end) {
                clear_state(r);
            }
            return BOTBOD_WS_REASM_DROPPED;
        }
    }

    if (is_frame_start) {
        if (op_code == 0x01u || op_code == 0x02u) {
            /* 新逻辑消息首帧：清空历史残片，建立新消息上下文 */
            clear_state(r);
            r->in_message = true;
            r->in_frame = true;
            r->msg_opcode = op_code;
            r->frame_base_offset = 0u;
            r->frame_expected_off = 0u;
            r->frame_payload_len = u_payload_len;
            r->frame_fin = fin;
        } else {
            /* RFC 6455 续传帧（op_code == 0x00）：必须承接已开启的消息；
             * 若同一续传帧在偏移 0 发生 0 字节短读重试，允许幂等承接而非误杀。 */
            if (!r->in_message) {
                return BOTBOD_WS_REASM_IGNORED;
            }
            if (r->in_frame) {
                if (r->frame_expected_off != 0u ||
                    u_payload_len != r->frame_payload_len ||
                    fin != r->frame_fin) {
                    return enter_drop_or_reset(r, fin, is_frame_end);
                }
            } else {
                r->in_frame = true;
                r->frame_base_offset = r->msg_len;
                r->frame_expected_off = 0u;
                r->frame_payload_len = u_payload_len;
                r->frame_fin = fin;
            }
        }
    } else {
        /* 同一帧因传输缓冲分块抵达的后续片段（payload_offset > 0） */
        if (!r->in_message || !r->in_frame || u_payload_off != r->frame_expected_off ||
            u_payload_len != r->frame_payload_len || fin != r->frame_fin) {
            return enter_drop_or_reset(r, fin, is_frame_end);
        }
        /* 防御校验：同一单帧内续块的操作码不得突变（例如文本块中途突变为二进制块） */
        if (op_code != 0x00u && op_code != r->msg_opcode) {
            return enter_drop_or_reset(r, fin, is_frame_end);
        }
    }

    /* 文本帧预留 1 字节结尾 '\0'，确保下游 JSON 解析器与字符串接口零越界 */
    size_t max_usable = (r->msg_opcode == 0x01u) ? (r->cap - 1u) : r->cap;

    /* 提前检测整帧声明长度或当前片段是否超出缓冲区上限，超限则安全丢弃整条消息 */
    if (r->frame_base_offset > max_usable ||
        u_payload_len > max_usable - r->frame_base_offset) {
        return enter_drop_or_reset(r, fin, is_frame_end);
    }

    if (u_data_len > 0u) {
        memcpy(r->buf + r->frame_base_offset + u_payload_off, data, u_data_len);
    }
    r->frame_expected_off = u_payload_off + u_data_len;
    r->msg_len = r->frame_base_offset + r->frame_expected_off;

    if (!is_frame_end) {
        return BOTBOD_WS_REASM_INCOMPLETE;
    }

    r->in_frame = false;
    if (!fin) {
        return BOTBOD_WS_REASM_INCOMPLETE;
    }

    /* 整条逻辑消息已完整重组完成 */
    uint8_t done_opcode = r->msg_opcode;
    size_t done_len = r->msg_len;
    if (done_opcode == 0x01u) {
        r->buf[done_len] = '\0';
    }
    clear_state(r);

    if (out_msg) {
        out_msg->opcode = done_opcode;
        out_msg->data = r->buf;
        out_msg->len = done_len;
    }
    return BOTBOD_WS_REASM_COMPLETE;
}
