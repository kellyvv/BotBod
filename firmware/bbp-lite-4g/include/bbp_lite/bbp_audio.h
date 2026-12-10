#ifndef BBP_LITE_AUDIO_H
#define BBP_LITE_AUDIO_H

#include "bbp_types.h"

#ifdef __cplusplus
extern "C" {
#endif

#define BBP_AUDIO_HEADER_SIZE   16U
#define BBP_AUDIO_MAGIC_0       0x42U
#define BBP_AUDIO_MAGIC_1       0x42U
#define BBP_AUDIO_VERSION_1     1U
#define BBP_AUDIO_MAX_PAYLOAD   16384U

#define BBP_AUDIO_FLAG_EOS      0x01U
#define BBP_AUDIO_FLAG_OFFLINE  0x02U
#define BBP_AUDIO_FLAG_RESERVED 0x0CU

/* 音频编码枚举 */
typedef enum {
    BBP_CODEC_OPUS = 0x01,
    BBP_CODEC_LC3 = 0x02,
    BBP_CODEC_PCM16LE = 0x03
} bbp_audio_codec_t;

/* 16 字节大端二进制音频帧头结构 */
typedef struct {
    uint8_t version;          /* 协议主版本，固定为 1 */
    bool end_of_stream;       /* 流尾标记（bit0） */
    bool offline_replay;      /* 断网离线补传标记（bit1） */
    bbp_audio_codec_t codec;  /* 音频编码类型 */
    uint32_t sample_rate_hz;  /* 采样率（8000 / 16000 / 24000 / 48000） */
    uint8_t channels;         /* 声道数（1 或 2） */
    uint8_t frame_ms;         /* 帧时长毫秒数（10 / 20 / 40 / 60） */
    uint16_t payload_len;     /* 负载字节数（0..16384） */
    uint32_t seq;             /* 回合内单调音频帧序号 */
    uint32_t timestamp_ms;    /* 相对回合起始毫秒时间戳 */
} bbp_audio_header_t;

/* 将音频帧头结构体打包为 16 字节网络大端字节序 */
bbp_err_t bbp_audio_header_pack(const bbp_audio_header_t *hdr, uint8_t out_buf[BBP_AUDIO_HEADER_SIZE]);

/* 从 16 字节网络大端字节序解包并严格校验音频帧头 */
bbp_err_t bbp_audio_header_unpack(const uint8_t in_buf[BBP_AUDIO_HEADER_SIZE], bbp_audio_header_t *out_hdr);

/* 打包完整二进制音频帧（16 字节帧头 + 紧随音频负载） */
bbp_err_t bbp_audio_frame_pack(const bbp_audio_header_t *hdr,
                               const uint8_t *payload,
                               uint8_t *out_frame,
                               size_t out_cap,
                               size_t *out_len);

/* 解包完整二进制音频帧并严格断言 frame_len == 16 + payload_len */
bbp_err_t bbp_audio_frame_unpack(const uint8_t *frame,
                                 size_t frame_len,
                                 bbp_audio_header_t *out_hdr,
                                 const uint8_t **out_payload);

/* 编码枚举合法性校验与字符串互转辅助函数 */
bool bbp_audio_codec_is_valid(bbp_audio_codec_t codec);
const char *bbp_audio_codec_to_str(bbp_audio_codec_t codec);
bbp_err_t bbp_audio_codec_from_str(const char *str, size_t len, bbp_audio_codec_t *out_codec);

#ifdef __cplusplus
}
#endif

#endif /* BBP_LITE_AUDIO_H */
