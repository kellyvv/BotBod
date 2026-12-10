#ifndef BBP_LITE_JSON_H
#define BBP_LITE_JSON_H

#include "bbp_types.h"

#ifdef __cplusplus
extern "C" {
#endif

/* 无堆分配流式 JSON 解析游标 */
typedef struct {
    const char *src;
    size_t len;
    size_t pos;
    uint8_t depth;
} bbp_json_cursor_t;

/* 无堆分配定长缓冲区 JSON 写入器 */
typedef struct {
    char *buf;
    size_t cap;
    size_t pos;
    bbp_err_t err;
} bbp_json_writer_t;

/* 初始化 JSON 解析游标 */
bbp_err_t bbp_json_cursor_init(bbp_json_cursor_t *cur, const char *src, size_t len);

/* 跳过 RFC 8259 定义的空白字符（空格、制表、换行、回车） */
void bbp_json_skip_ws(bbp_json_cursor_t *cur);

/* 预读当前非空白字符后的下一个字节，不推进游标 */
bbp_err_t bbp_json_peek_char(bbp_json_cursor_t *cur, char *out_ch);

/* 期望并消费一个非空白字符 */
bbp_err_t bbp_json_expect_char(bbp_json_cursor_t *cur, char expected);

/* 读取并解码 JSON 字符串（含全部转义与 UTF-16 代理对转 UTF-8） */
bbp_err_t bbp_json_read_string(bbp_json_cursor_t *cur,
                               char *out_str,
                               size_t out_cap,
                               size_t *out_len);

/* 读取 JSON 字符串并区分缓冲超限与语法错误 */
bbp_err_t bbp_json_read_string_exact(bbp_json_cursor_t *cur,
                                     char *out_str,
                                     size_t out_cap,
                                     size_t *out_len);

/* 读取非负 64 位整数（拒绝负号、正号、前导零、小数指数及溢出） */
bbp_err_t bbp_json_read_u64(bbp_json_cursor_t *cur, uint64_t *out_val);

/* 读取布尔值（true 或 false） */
bbp_err_t bbp_json_read_bool(bbp_json_cursor_t *cur, bool *out_val);

/* 严格校验并跳过任意合法 JSON 值（用于忽略未知扩展字段） */
bbp_err_t bbp_json_skip_value(bbp_json_cursor_t *cur);

/* 校验并截取一个完整 JSON 对象原始文本切片（用于透传 params/payload） */
bbp_err_t bbp_json_read_raw_object(bbp_json_cursor_t *cur,
                                   char *out_json,
                                   size_t out_cap,
                                   size_t *out_len);

/* 确认游标到达输入末尾（仅允许尾随空白，拒绝尾随垃圾数据） */
bbp_err_t bbp_json_expect_eof(bbp_json_cursor_t *cur);

/* 初始化 JSON 写入器 */
bbp_err_t bbp_json_writer_init(bbp_json_writer_t *w, char *buf, size_t cap);

/* 向写入器追加原始 ASCII 片段或单字符 */
void bbp_json_write_raw(bbp_json_writer_t *w, const char *raw, size_t len);
void bbp_json_write_char(bbp_json_writer_t *w, char ch);

/* 向写入器追加带双引号和 RFC 8259 转义的 UTF-8 字符串 */
void bbp_json_write_escaped_str(bbp_json_writer_t *w, const char *str);

/* 写入键值对辅助函数（自动处理逗号分隔符） */
void bbp_json_write_key(bbp_json_writer_t *w, const char *key, bool *need_comma);
void bbp_json_write_kv_str(bbp_json_writer_t *w, const char *key, const char *val, bool *need_comma);
void bbp_json_write_kv_u64(bbp_json_writer_t *w, const char *key, uint64_t val, bool *need_comma);
void bbp_json_write_kv_bool(bbp_json_writer_t *w, const char *key, bool val, bool *need_comma);
void bbp_json_write_kv_raw(bbp_json_writer_t *w, const char *key, const char *raw_json, bool *need_comma);
void bbp_json_write_kv_compact_raw(bbp_json_writer_t *w, const char *key, const char *raw_json, bool *need_comma);

#ifdef __cplusplus
}
#endif

#endif /* BBP_LITE_JSON_H */
