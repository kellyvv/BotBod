#ifndef BBP_LITE_QUEUE_H
#define BBP_LITE_QUEUE_H

#include "bbp_types.h"

#ifdef __cplusplus
extern "C" {
#endif

/* 单个离线槽位载荷字节上限（默认 4608 字节足以容纳完整 device.manifest，可由编译宏覆写） */
#ifndef BBP_QUEUE_MAX_ITEM_BYTES
#define BBP_QUEUE_MAX_ITEM_BYTES 4608U
#endif

/* 离线队列单个缓存条目 */
typedef struct {
    uint8_t data[BBP_QUEUE_MAX_ITEM_BYTES];
    size_t len;
    uint64_t queued_at_ms;
    uint32_t seq;
    bool is_binary;
} bbp_queue_item_t;

/* 断网离线防丢环形队列（零动态分配） */
typedef struct {
    bbp_queue_item_t *slots; /* 由调用方提供的静态数组 */
    size_t capacity;         /* 最大槽位数（> 0） */
    size_t head;             /* 队头读取索引 */
    size_t tail;             /* 队尾写入索引 */
    size_t count;            /* 当前尚未确认释放的条目数 */
    size_t used_bytes;       /* 当前尚未确认释放的累计有效载荷字节数 */
    uint32_t overflow_count; /* 满队列拒收计数 */
    bool in_flight;          /* 队头已吐出等待服务端 ACK */
} bbp_offline_queue_t;

/* 初始化离线环形队列 */
bbp_err_t bbp_queue_init(bbp_offline_queue_t *q, bbp_queue_item_t *slots, size_t capacity);

/* 入队一条报文；满队列时严禁覆盖旧报文，返回 BBP_ERR_QUEUE_FULL 并递增 overflow_count */
bbp_err_t bbp_queue_enqueue(bbp_offline_queue_t *q,
                            const uint8_t *data,
                            size_t len,
                            uint64_t queued_at_ms,
                            uint32_t seq,
                            bool is_binary);

/* 锁定并只读取出队头待发送条目，置位 in_flight（未收到 ACK 前不释放） */
bbp_err_t bbp_queue_peek_for_send(bbp_offline_queue_t *q, const bbp_queue_item_t **out_item);

/* 收到服务端确认后正式弹出队头，推进 head 并回收计数与占用字节 */
bbp_err_t bbp_queue_ack_head(bbp_offline_queue_t *q);

/* 断网重连后重置在途标记，保留未确认队头以便严格 FIFO 重发 */
bbp_err_t bbp_queue_reset_in_flight(bbp_offline_queue_t *q);

#ifdef __cplusplus
}
#endif

#endif /* BBP_LITE_QUEUE_H */
