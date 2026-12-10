#ifndef BBP_LITE_TYPES_H
#define BBP_LITE_TYPES_H

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

/* 协议主版本号常量 */
#define BBP_PROTOCOL_VERSION "1.0"

/* UTF-8 字节上限与协议字段尺寸限制 */
#define BBP_ID_MAX_LEN               64U
#define BBP_NODE_ID_MAX_LEN          128U
#define BBP_MODEL_ID_MAX_LEN         64U
#define BBP_DISPLAY_NAME_MAX_LEN     128U
#define BBP_FW_VERSION_MAX_LEN       64U
#define BBP_BOT_ID_MAX_LEN           64U
#define BBP_TURN_ID_MAX_LEN          64U
#define BBP_TASK_ID_MAX_LEN          128U
#define BBP_CARD_ID_MAX_LEN          64U
#define BBP_WIDGET_ID_MAX_LEN        79U
#define BBP_ACTION_ID_MAX_LEN        64U
#define BBP_UUID_STR_LEN             36U
#define BBP_NONCE_MIN_LEN            32U
#define BBP_NONCE_MAX_LEN            128U
#define BBP_GUIDE_MAX_UTF8_BYTES     4096U
#define BBP_LABEL_MAX_UTF8_BYTES     191U
#define BBP_OPTION_MAX_UTF8_BYTES    191U
#define BBP_UI_CARD_MAX_ACTIONS      8U
#define BBP_APPROVAL_MIN_OPTIONS     2U
#define BBP_APPROVAL_MAX_OPTIONS     8U

/* 可由编译宏覆写的定长文本缓冲上限（按 4 字节 UTF-8 码点预算对齐） */
#ifndef BBP_TURN_TEXT_BUF_SIZE
#define BBP_TURN_TEXT_BUF_SIZE       (16384U * 4U + 1U)
#endif

#ifndef BBP_TURN_DELTA_BUF_SIZE
#define BBP_TURN_DELTA_BUF_SIZE      4096U
#endif

#ifndef BBP_FINAL_TEXT_BUF_SIZE
#define BBP_FINAL_TEXT_BUF_SIZE      (16384U * 4U + 1U)
#endif

#ifndef BBP_ERROR_CODE_MAX_LEN
#define BBP_ERROR_CODE_MAX_LEN       64U
#endif

#ifndef BBP_ERROR_MSG_MAX_LEN
#define BBP_ERROR_MSG_MAX_LEN        256U
#endif

#ifndef BBP_TURN_AUDIO_B64_BUF_SIZE
#define BBP_TURN_AUDIO_B64_BUF_SIZE  22016U
#endif

#ifndef BBP_RAW_JSON_BUF_SIZE
#define BBP_RAW_JSON_BUF_SIZE        2048U
#endif

#ifndef BBP_JSON_MAX_DEPTH
#define BBP_JSON_MAX_DEPTH           16U
#endif

/* 统一错误码定义 */
typedef enum {
    BBP_OK = 0,
    BBP_ERR_INVALID_ARG = -1,       /* 空指针、容量为零或非法参数 */
    BBP_ERR_BUFFER_TOO_SMALL = -2,  /* 输出缓冲区或定长槽位容量不足 */
    BBP_ERR_INVALID_JSON = -3,      /* 语法错误、截断、尾随字符、代理项错误或超深嵌套 */
    BBP_ERR_SCHEMA_MISMATCH = -4,   /* 版本错误、缺必填键、枚举非法、格式或范围越界 */
    BBP_ERR_UTF8_TOO_LONG = -5,     /* 字符串合法但超出 UTF-8 字节预算 */
    BBP_ERR_INVALID_MAGIC = -6,     /* 音频帧头魔数非 0x42 0x42 */
    BBP_ERR_INVALID_FRAME = -7,     /* 音频帧版本、保留位、枚举或长度不合法 */
    BBP_ERR_QUEUE_FULL = -8,        /* 离线队列已满：拒绝新入队并递增溢出计数 */
    BBP_ERR_QUEUE_EMPTY = -9,       /* 离线队列为空 */
    BBP_ERR_NOT_IN_FLIGHT = -10,    /* 队头未处于已吐出待确认状态 */
    BBP_ERR_ALREADY_IN_FLIGHT = -11,/* 已有队头等待确认，不可重复吐出 */
    BBP_ERR_INTERNAL = -12          /* 内部状态异常 */
} bbp_err_t;

/* 终端运行八态枚举（全小写线格式） */
typedef enum {
    BBP_STATE_IDLE = 0,
    BBP_STATE_LISTENING = 1,
    BBP_STATE_THINKING = 2,
    BBP_STATE_RESPONDING = 3,
    BBP_STATE_SPEAKING = 4,
    BBP_STATE_WAITING_APPROVAL = 5,
    BBP_STATE_ERROR = 6,
    BBP_STATE_OFFLINE = 7
} bbp_terminal_state_t;

/* 返回错误码对应的只读中文描述 */
const char *bbp_err_str(bbp_err_t err);

/* 终端状态与规范字符串双向转换及合法性校验 */
bool bbp_terminal_state_is_valid(bbp_terminal_state_t state);
const char *bbp_terminal_state_to_str(bbp_terminal_state_t state);
bbp_err_t bbp_terminal_state_from_str(const char *str, size_t len, bbp_terminal_state_t *out_state);

/* 校验标准 UTF-8 编码合法性并统计 Unicode 码点数 */
bbp_err_t bbp_utf8_validate(const char *str, size_t byte_len, size_t *out_codepoints);

#ifdef __cplusplus
}
#endif

#endif /* BBP_LITE_TYPES_H */
