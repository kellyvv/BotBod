#include "bbp_lite/bbp_audio.h"

#include <string.h>

static bbp_err_t sample_rate_to_code(uint32_t hz, uint8_t *out_code) {
    switch (hz) {
    case 16000U:
        *out_code = 0x01U;
        return BBP_OK;
    case 24000U:
        *out_code = 0x02U;
        return BBP_OK;
    case 8000U:
        *out_code = 0x03U;
        return BBP_OK;
    case 48000U:
        *out_code = 0x04U;
        return BBP_OK;
    default:
        return BBP_ERR_INVALID_FRAME;
    }
}

static bbp_err_t code_to_sample_rate(uint8_t code, uint32_t *out_hz) {
    switch (code) {
    case 0x01U:
        *out_hz = 16000U;
        return BBP_OK;
    case 0x02U:
        *out_hz = 24000U;
        return BBP_OK;
    case 0x03U:
        *out_hz = 8000U;
        return BBP_OK;
    case 0x04U:
        *out_hz = 48000U;
        return BBP_OK;
    default:
        return BBP_ERR_INVALID_FRAME;
    }
}

static bbp_err_t frame_ms_to_code(uint8_t frame_ms, uint8_t *out_code) {
    switch (frame_ms) {
    case 10U:
        *out_code = 0x01U;
        return BBP_OK;
    case 20U:
        *out_code = 0x02U;
        return BBP_OK;
    case 40U:
        *out_code = 0x03U;
        return BBP_OK;
    case 60U:
        *out_code = 0x04U;
        return BBP_OK;
    default:
        return BBP_ERR_INVALID_FRAME;
    }
}

static bbp_err_t code_to_frame_ms(uint8_t code, uint8_t *out_frame_ms) {
    switch (code) {
    case 0x01U:
        *out_frame_ms = 10U;
        return BBP_OK;
    case 0x02U:
        *out_frame_ms = 20U;
        return BBP_OK;
    case 0x03U:
        *out_frame_ms = 40U;
        return BBP_OK;
    case 0x04U:
        *out_frame_ms = 60U;
        return BBP_OK;
    default:
        return BBP_ERR_INVALID_FRAME;
    }
}

bool bbp_audio_codec_is_valid(bbp_audio_codec_t codec) {
    return codec == BBP_CODEC_OPUS || codec == BBP_CODEC_LC3 || codec == BBP_CODEC_PCM16LE;
}

const char *bbp_audio_codec_to_str(bbp_audio_codec_t codec) {
    switch (codec) {
    case BBP_CODEC_OPUS:
        return "opus";
    case BBP_CODEC_LC3:
        return "lc3";
    case BBP_CODEC_PCM16LE:
        return "pcm16le";
    default:
        return "unknown";
    }
}

bbp_err_t bbp_audio_codec_from_str(const char *str, size_t len, bbp_audio_codec_t *out_codec) {
    if (str == NULL || out_codec == NULL) {
        return BBP_ERR_INVALID_ARG;
    }
    if (len == 4U && memcmp(str, "opus", 4U) == 0) {
        *out_codec = BBP_CODEC_OPUS;
        return BBP_OK;
    }
    if (len == 3U && memcmp(str, "lc3", 3U) == 0) {
        *out_codec = BBP_CODEC_LC3;
        return BBP_OK;
    }
    if (len == 7U && memcmp(str, "pcm16le", 7U) == 0) {
        *out_codec = BBP_CODEC_PCM16LE;
        return BBP_OK;
    }
    return BBP_ERR_SCHEMA_MISMATCH;
}

bbp_err_t bbp_audio_header_pack(const bbp_audio_header_t *hdr, uint8_t out_buf[BBP_AUDIO_HEADER_SIZE]) {
    uint8_t rate_code = 0U;
    uint8_t frame_ms_code = 0U;
    uint8_t ver_flags = 0U;

    if (hdr == NULL || out_buf == NULL) {
        return BBP_ERR_INVALID_ARG;
    }
    if (hdr->version != BBP_AUDIO_VERSION_1) {
        return BBP_ERR_INVALID_FRAME;
    }
    if (!bbp_audio_codec_is_valid(hdr->codec)) {
        return BBP_ERR_INVALID_FRAME;
    }
    if (sample_rate_to_code(hdr->sample_rate_hz, &rate_code) != BBP_OK) {
        return BBP_ERR_INVALID_FRAME;
    }
    if (hdr->channels != 1U && hdr->channels != 2U) {
        return BBP_ERR_INVALID_FRAME;
    }
    if (frame_ms_to_code(hdr->frame_ms, &frame_ms_code) != BBP_OK) {
        return BBP_ERR_INVALID_FRAME;
    }
    if (hdr->payload_len > BBP_AUDIO_MAX_PAYLOAD) {
        return BBP_ERR_INVALID_FRAME;
    }

    ver_flags = (uint8_t)((hdr->version & 0x0FU) << 4);
    if (hdr->end_of_stream) {
        ver_flags |= BBP_AUDIO_FLAG_EOS;
    }
    if (hdr->offline_replay) {
        ver_flags |= BBP_AUDIO_FLAG_OFFLINE;
    }

    out_buf[0] = BBP_AUDIO_MAGIC_0;
    out_buf[1] = BBP_AUDIO_MAGIC_1;
    out_buf[2] = ver_flags;
    out_buf[3] = (uint8_t)hdr->codec;
    out_buf[4] = rate_code;
    out_buf[5] = (uint8_t)(((hdr->channels & 0x0FU) << 4) | (frame_ms_code & 0x0FU));

    /* 显式位运算写入大端 16 位长度与 32 位序号、时间戳 */
    out_buf[6] = (uint8_t)((hdr->payload_len >> 8) & 0xFFU);
    out_buf[7] = (uint8_t)(hdr->payload_len & 0xFFU);

    out_buf[8] = (uint8_t)((hdr->seq >> 24) & 0xFFU);
    out_buf[9] = (uint8_t)((hdr->seq >> 16) & 0xFFU);
    out_buf[10] = (uint8_t)((hdr->seq >> 8) & 0xFFU);
    out_buf[11] = (uint8_t)(hdr->seq & 0xFFU);

    out_buf[12] = (uint8_t)((hdr->timestamp_ms >> 24) & 0xFFU);
    out_buf[13] = (uint8_t)((hdr->timestamp_ms >> 16) & 0xFFU);
    out_buf[14] = (uint8_t)((hdr->timestamp_ms >> 8) & 0xFFU);
    out_buf[15] = (uint8_t)(hdr->timestamp_ms & 0xFFU);

    return BBP_OK;
}

bbp_err_t bbp_audio_header_unpack(const uint8_t in_buf[BBP_AUDIO_HEADER_SIZE], bbp_audio_header_t *out_hdr) {
    uint8_t version = 0U;
    uint8_t reserved = 0U;
    uint8_t codec_code = 0U;
    uint8_t rate_code = 0U;
    uint8_t channels = 0U;
    uint8_t frame_ms_code = 0U;
    uint32_t sample_rate_hz = 0U;
    uint8_t frame_ms = 0U;
    uint16_t payload_len = 0U;

    if (in_buf == NULL || out_hdr == NULL) {
        return BBP_ERR_INVALID_ARG;
    }

    if (in_buf[0] != BBP_AUDIO_MAGIC_0 || in_buf[1] != BBP_AUDIO_MAGIC_1) {
        return BBP_ERR_INVALID_MAGIC;
    }

    version = (uint8_t)(in_buf[2] >> 4);
    if (version != BBP_AUDIO_VERSION_1) {
        return BBP_ERR_INVALID_FRAME;
    }

    reserved = (uint8_t)(in_buf[2] & BBP_AUDIO_FLAG_RESERVED);
    if (reserved != 0U) {
        return BBP_ERR_INVALID_FRAME;
    }

    codec_code = in_buf[3];
    if (!bbp_audio_codec_is_valid((bbp_audio_codec_t)codec_code)) {
        return BBP_ERR_INVALID_FRAME;
    }

    rate_code = in_buf[4];
    if (code_to_sample_rate(rate_code, &sample_rate_hz) != BBP_OK) {
        return BBP_ERR_INVALID_FRAME;
    }

    channels = (uint8_t)(in_buf[5] >> 4);
    frame_ms_code = (uint8_t)(in_buf[5] & 0x0FU);
    if (channels != 1U && channels != 2U) {
        return BBP_ERR_INVALID_FRAME;
    }
    if (code_to_frame_ms(frame_ms_code, &frame_ms) != BBP_OK) {
        return BBP_ERR_INVALID_FRAME;
    }

    payload_len = (uint16_t)(((uint16_t)in_buf[6] << 8) | (uint16_t)in_buf[7]);
    if (payload_len > BBP_AUDIO_MAX_PAYLOAD) {
        return BBP_ERR_INVALID_FRAME;
    }

    out_hdr->version = version;
    out_hdr->end_of_stream = (in_buf[2] & BBP_AUDIO_FLAG_EOS) != 0U;
    out_hdr->offline_replay = (in_buf[2] & BBP_AUDIO_FLAG_OFFLINE) != 0U;
    out_hdr->codec = (bbp_audio_codec_t)codec_code;
    out_hdr->sample_rate_hz = sample_rate_hz;
    out_hdr->channels = channels;
    out_hdr->frame_ms = frame_ms;
    out_hdr->payload_len = payload_len;
    out_hdr->seq = ((uint32_t)in_buf[8] << 24) |
                   ((uint32_t)in_buf[9] << 16) |
                   ((uint32_t)in_buf[10] << 8) |
                   (uint32_t)in_buf[11];
    out_hdr->timestamp_ms = ((uint32_t)in_buf[12] << 24) |
                            ((uint32_t)in_buf[13] << 16) |
                            ((uint32_t)in_buf[14] << 8) |
                            (uint32_t)in_buf[15];

    return BBP_OK;
}

bbp_err_t bbp_audio_frame_pack(const bbp_audio_header_t *hdr,
                               const uint8_t *payload,
                               uint8_t *out_frame,
                               size_t out_cap,
                               size_t *out_len) {
    uint8_t tmp_hdr[BBP_AUDIO_HEADER_SIZE];
    bbp_err_t err = BBP_OK;
    size_t total_len = 0U;

    if (hdr == NULL || out_frame == NULL || out_len == NULL || out_cap == 0U) {
        return BBP_ERR_INVALID_ARG;
    }
    if (hdr->payload_len > 0U && payload == NULL) {
        return BBP_ERR_INVALID_ARG;
    }

    err = bbp_audio_header_pack(hdr, tmp_hdr);
    if (err != BBP_OK) {
        return err;
    }

    total_len = (size_t)BBP_AUDIO_HEADER_SIZE + (size_t)hdr->payload_len;
    if (out_cap < total_len) {
        return BBP_ERR_BUFFER_TOO_SMALL;
    }

    memcpy(out_frame, tmp_hdr, BBP_AUDIO_HEADER_SIZE);
    if (hdr->payload_len > 0U) {
        memcpy(out_frame + BBP_AUDIO_HEADER_SIZE, payload, hdr->payload_len);
    }
    *out_len = total_len;
    return BBP_OK;
}

bbp_err_t bbp_audio_frame_unpack(const uint8_t *frame,
                                 size_t frame_len,
                                 bbp_audio_header_t *out_hdr,
                                 const uint8_t **out_payload) {
    bbp_audio_header_t tmp_hdr;
    bbp_err_t err = BBP_OK;

    if (frame == NULL || out_hdr == NULL || frame_len == 0U) {
        return BBP_ERR_INVALID_ARG;
    }
    if (frame_len < BBP_AUDIO_HEADER_SIZE) {
        return BBP_ERR_INVALID_FRAME;
    }

    err = bbp_audio_header_unpack(frame, &tmp_hdr);
    if (err != BBP_OK) {
        return err;
    }

    if (frame_len != (size_t)BBP_AUDIO_HEADER_SIZE + (size_t)tmp_hdr.payload_len) {
        return BBP_ERR_INVALID_FRAME;
    }

    *out_hdr = tmp_hdr;
    if (out_payload != NULL) {
        *out_payload = (tmp_hdr.payload_len > 0U) ? (frame + BBP_AUDIO_HEADER_SIZE) : NULL;
    }
    return BBP_OK;
}
