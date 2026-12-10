#include "bbp_lite/bbp_lite.h"

#include <errno.h>
#include <limits.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

/* 静态全局工作区，遵循零堆分配与零大栈帧约束 */
static bbp_envelope_t g_env;
static char g_json_buf[262144];
static char g_stdin_buf[262144];
static bbp_queue_item_t g_queue_slots[16];
static bbp_client_ctx_t g_client;

static bool copy_cstr(const char *field_name, char *dst, size_t dst_cap, const char *src) {
    size_t len = 0U;
    if (dst == NULL || dst_cap == 0U || src == NULL) {
        fprintf(stderr, "参数 %s 无效：空指针或缓冲区容量为零\n", field_name != NULL ? field_name : "未知字段");
        return false;
    }
    len = strlen(src);
    if (len >= dst_cap) {
        fprintf(stderr, "参数 %s 超出最大长度上限 (%lu 字节，实际 %lu 字节)\n",
                field_name != NULL ? field_name : "未知字段",
                (unsigned long)(dst_cap - 1U),
                (unsigned long)len);
        return false;
    }
    memcpy(dst, src, len);
    dst[len] = '\0';
    return true;
}

static bool parse_u64_arg(const char *s, uint64_t *out) {
    char *endptr = NULL;
    unsigned long long val = 0ULL;
    size_t i = 0U;
    if (s == NULL || out == NULL || s[0] == '\0') {
        return false;
    }
    /* 严格限定纯十进制无符号整数，拒绝正负号、空白与非十进制前缀 */
    for (i = 0U; s[i] != '\0'; i++) {
        if (s[i] < '0' || s[i] > '9') {
            return false;
        }
    }
    errno = 0;
    val = strtoull(s, &endptr, 10);
    if (errno == ERANGE || endptr == s || *endptr != '\0') {
        return false;
    }
#if ULLONG_MAX > UINT64_MAX
    if (val > (unsigned long long)UINT64_MAX) {
        return false;
    }
#endif
    *out = (uint64_t)val;
    return true;
}

static bool parse_u64_flag(const char *flag, const char *s, uint64_t *out) {
    if (!parse_u64_arg(s, out)) {
        fprintf(stderr, "参数 %s 值 \"%s\" 非法或超出 64 位无符号整数范围\n", flag, s != NULL ? s : "");
        return false;
    }
    return true;
}

static bool parse_u32_flag(const char *flag, const char *s, uint32_t *out) {
    uint64_t val = 0ULL;
    if (!parse_u64_arg(s, &val) || val > (uint64_t)UINT32_MAX) {
        fprintf(stderr, "参数 %s 值 \"%s\" 非法或超出 uint32 范围 (0..%lu)\n",
                flag,
                s != NULL ? s : "",
                (unsigned long)UINT32_MAX);
        return false;
    }
    *out = (uint32_t)val;
    return true;
}

static bool parse_u16_flag(const char *flag, const char *s, uint16_t *out) {
    uint64_t val = 0ULL;
    if (!parse_u64_arg(s, &val) || val > (uint64_t)UINT16_MAX) {
        fprintf(stderr, "参数 %s 值 \"%s\" 非法或超出 uint16 范围 (0..%u)\n",
                flag,
                s != NULL ? s : "",
                (unsigned)UINT16_MAX);
        return false;
    }
    *out = (uint16_t)val;
    return true;
}

static bool parse_u8_flag(const char *flag, const char *s, uint8_t *out) {
    uint64_t val = 0ULL;
    if (!parse_u64_arg(s, &val) || val > (uint64_t)UINT8_MAX) {
        fprintf(stderr, "参数 %s 值 \"%s\" 非法或超出 uint8 范围 (0..%u)\n",
                flag,
                s != NULL ? s : "",
                (unsigned)UINT8_MAX);
        return false;
    }
    *out = (uint8_t)val;
    return true;
}

static bool parse_size_flag(const char *flag, const char *s, size_t *out) {
    uint64_t val = 0ULL;
    if (!parse_u64_arg(s, &val)) {
        fprintf(stderr, "参数 %s 值 \"%s\" 非法或超出无符号整数范围\n", flag, s != NULL ? s : "");
        return false;
    }
#if SIZE_MAX < UINT64_MAX
    if (val > (uint64_t)SIZE_MAX) {
        fprintf(stderr, "参数 %s 值 \"%s\" 超出 size_t 范围\n", flag, s != NULL ? s : "");
        return false;
    }
#endif
    *out = (size_t)val;
    return true;
}

static int hex_nibble(char c) {
    if (c >= '0' && c <= '9') {
        return c - '0';
    }
    if (c >= 'a' && c <= 'f') {
        return 10 + (c - 'a');
    }
    if (c >= 'A' && c <= 'F') {
        return 10 + (c - 'A');
    }
    return -1;
}

static int cmd_emit_manifest(int argc, char **argv) {
    int i = 0;
    size_t out_len = 0U;
    bbp_err_t err = BBP_OK;

    bbp_envelope_init(&g_env, BBP_MSG_DEVICE_MANIFEST);
    if (!copy_cstr("id", g_env.id, sizeof(g_env.id), "cli-manifest-001")) {
        return 2;
    }
    g_env.ts = 1796335200000ULL;
    g_env.seq = 0ULL;

    if (!copy_cstr("node_id", g_env.payload.device_manifest.node_id, sizeof(g_env.payload.device_manifest.node_id), "cat1-4g-badge-01") ||
        !copy_cstr("model_id", g_env.payload.device_manifest.model_id, sizeof(g_env.payload.device_manifest.model_id), "esp32-4g-cat1") ||
        !copy_cstr("display_name", g_env.payload.device_manifest.display_name, sizeof(g_env.payload.device_manifest.display_name), "4G Cat.1 随身工牌") ||
        !copy_cstr("firmware_version", g_env.payload.device_manifest.firmware_version, sizeof(g_env.payload.device_manifest.firmware_version), "1.0.0")) {
        return 2;
    }
    g_env.payload.device_manifest.has_active_bot_id = true;
    if (!copy_cstr("active_bot_id", g_env.payload.device_manifest.active_bot_id, sizeof(g_env.payload.device_manifest.active_bot_id), "grok-bot")) {
        return 2;
    }

    g_env.payload.device_manifest.audio.codecs[0] = BBP_CODEC_OPUS;
    g_env.payload.device_manifest.audio.codecs[1] = BBP_CODEC_LC3;
    g_env.payload.device_manifest.audio.codec_count = 2U;
    g_env.payload.device_manifest.audio.sample_rates[0] = 16000U;
    g_env.payload.device_manifest.audio.sample_rate_count = 1U;
    g_env.payload.device_manifest.audio.frame_ms = 20U;

    g_env.payload.device_manifest.has_screen = true;
    g_env.payload.device_manifest.screen.has_screen = true;
    g_env.payload.device_manifest.screen.has_shape = true;
    g_env.payload.device_manifest.screen.shape = BBP_SCREEN_EPD;
    g_env.payload.device_manifest.screen.has_width = true;
    g_env.payload.device_manifest.screen.width = 200U;
    g_env.payload.device_manifest.screen.has_height = true;
    g_env.payload.device_manifest.screen.height = 200U;

    g_env.payload.device_manifest.capabilities.buttons = true;
    g_env.payload.device_manifest.capabilities.sensors = true;
    g_env.payload.device_manifest.capabilities.camera = false;
    g_env.payload.device_manifest.capabilities.offline_queue = true;

    g_env.payload.device_manifest.has_guide = true;
    if (!copy_cstr("guide", g_env.payload.device_manifest.guide, sizeof(g_env.payload.device_manifest.guide), "支持断网语音缓存与物理确认审批。")) {
        return 2;
    }

    for (i = 2; i < argc; i++) {
        if (strcmp(argv[i], "--node-id") == 0) {
            if (i + 1 >= argc) {
                fprintf(stderr, "选项 %s 缺少参数值\n", argv[i]);
                return 2;
            }
            if (!copy_cstr("--node-id", g_env.payload.device_manifest.node_id, sizeof(g_env.payload.device_manifest.node_id), argv[++i])) {
                return 2;
            }
        } else if (strcmp(argv[i], "--bot-id") == 0) {
            if (i + 1 >= argc) {
                fprintf(stderr, "选项 %s 缺少参数值\n", argv[i]);
                return 2;
            }
            if (!copy_cstr("--bot-id", g_env.payload.device_manifest.active_bot_id, sizeof(g_env.payload.device_manifest.active_bot_id), argv[++i])) {
                return 2;
            }
        } else if (strcmp(argv[i], "--guide") == 0) {
            if (i + 1 >= argc) {
                fprintf(stderr, "选项 %s 缺少参数值\n", argv[i]);
                return 2;
            }
            if (!copy_cstr("--guide", g_env.payload.device_manifest.guide, sizeof(g_env.payload.device_manifest.guide), argv[++i])) {
                return 2;
            }
        } else if (strcmp(argv[i], "--seq") == 0) {
            uint64_t seq = 0U;
            if (i + 1 >= argc) {
                fprintf(stderr, "选项 %s 缺少参数值\n", argv[i]);
                return 2;
            }
            if (!parse_u64_flag("--seq", argv[++i], &seq)) {
                return 2;
            }
            g_env.seq = seq;
        } else {
            fprintf(stderr, "emit-manifest 未知选项或多余参数: %s\n", argv[i]);
            return 2;
        }
    }

    err = bbp_envelope_encode(&g_env, g_json_buf, sizeof(g_json_buf), &out_len);
    if (err != BBP_OK) {
        fprintf(stderr, "编码失败: %s\n", bbp_err_str(err));
        return 1;
    }
    printf("%s\n", g_json_buf);
    return 0;
}

static int cmd_emit_turn_start(int argc, char **argv) {
    int i = 0;
    size_t out_len = 0U;
    bbp_err_t err = BBP_OK;

    bbp_envelope_init(&g_env, BBP_MSG_TURN_START);
    if (!copy_cstr("id", g_env.id, sizeof(g_env.id), "cli-turn-start-001")) {
        return 2;
    }
    g_env.ts = 1796335201000ULL;
    g_env.seq = 1ULL;
    if (!copy_cstr("turn_id", g_env.payload.turn_start.turn_id, sizeof(g_env.payload.turn_start.turn_id), "turn-001")) {
        return 2;
    }
    g_env.payload.turn_start.has_bot_id = true;
    if (!copy_cstr("bot_id", g_env.payload.turn_start.bot_id, sizeof(g_env.payload.turn_start.bot_id), "grok-bot")) {
        return 2;
    }
    g_env.payload.turn_start.modality = BBP_MODALITY_VOICE;
    g_env.payload.turn_start.has_codec = true;
    g_env.payload.turn_start.codec = BBP_CODEC_OPUS;
    g_env.payload.turn_start.has_sample_rate = true;
    g_env.payload.turn_start.sample_rate = 16000U;

    for (i = 2; i < argc; i++) {
        if (strcmp(argv[i], "--turn-id") == 0) {
            if (i + 1 >= argc) {
                fprintf(stderr, "选项 %s 缺少参数值\n", argv[i]);
                return 2;
            }
            if (!copy_cstr("--turn-id", g_env.payload.turn_start.turn_id, sizeof(g_env.payload.turn_start.turn_id), argv[++i])) {
                return 2;
            }
        } else if (strcmp(argv[i], "--bot-id") == 0) {
            if (i + 1 >= argc) {
                fprintf(stderr, "选项 %s 缺少参数值\n", argv[i]);
                return 2;
            }
            if (!copy_cstr("--bot-id", g_env.payload.turn_start.bot_id, sizeof(g_env.payload.turn_start.bot_id), argv[++i])) {
                return 2;
            }
        } else if (strcmp(argv[i], "--offline") == 0) {
            g_env.payload.turn_start.has_offline_queued = true;
            g_env.payload.turn_start.offline_queued = true;
            g_env.payload.turn_start.has_queued_at_ms = true;
            g_env.payload.turn_start.queued_at_ms = 1796335200500ULL;
        } else {
            fprintf(stderr, "emit-turn-start 未知选项或多余参数: %s\n", argv[i]);
            return 2;
        }
    }

    err = bbp_envelope_encode(&g_env, g_json_buf, sizeof(g_json_buf), &out_len);
    if (err != BBP_OK) {
        fprintf(stderr, "编码失败: %s\n", bbp_err_str(err));
        return 1;
    }
    printf("%s\n", g_json_buf);
    return 0;
}

static int cmd_emit_all_primitives(int argc, char **argv) {
    size_t t = 0U;
    size_t out_len = 0U;

    if (argc > 2) {
        fprintf(stderr, "子命令 %s 不接受额外参数: %s\n", argv[1], argv[2]);
        return 2;
    }

    for (t = 0U; t < (size_t)BBP_MSG_TYPE_COUNT; t++) {
        bbp_err_t err = BBP_OK;
        bool ok = true;
        bbp_envelope_init(&g_env, (bbp_msg_type_t)t);
        snprintf(g_env.id, sizeof(g_env.id), "cli-prim-%02lu", (unsigned long)t);
        g_env.ts = 1796335200000ULL + (uint64_t)t * 100ULL;
        g_env.seq = (uint64_t)t;

        switch ((bbp_msg_type_t)t) {
        case BBP_MSG_DEVICE_MANIFEST:
            ok = copy_cstr("node_id", g_env.payload.device_manifest.node_id, sizeof(g_env.payload.device_manifest.node_id), "cat1-4g-badge-01") &&
                 copy_cstr("model_id", g_env.payload.device_manifest.model_id, sizeof(g_env.payload.device_manifest.model_id), "esp32-4g-cat1") &&
                 copy_cstr("display_name", g_env.payload.device_manifest.display_name, sizeof(g_env.payload.device_manifest.display_name), "随身蜂窝工牌") &&
                 copy_cstr("firmware_version", g_env.payload.device_manifest.firmware_version, sizeof(g_env.payload.device_manifest.firmware_version), "1.0.0") &&
                 copy_cstr("active_bot_id", g_env.payload.device_manifest.active_bot_id, sizeof(g_env.payload.device_manifest.active_bot_id), "coze") &&
                 copy_cstr("guide", g_env.payload.device_manifest.guide, sizeof(g_env.payload.device_manifest.guide), "蜂窝工牌操作指南");
            g_env.payload.device_manifest.has_active_bot_id = true;
            g_env.payload.device_manifest.audio.codecs[0] = BBP_CODEC_OPUS;
            g_env.payload.device_manifest.audio.codec_count = 1U;
            g_env.payload.device_manifest.audio.sample_rates[0] = 16000U;
            g_env.payload.device_manifest.audio.sample_rate_count = 1U;
            g_env.payload.device_manifest.audio.frame_ms = 20U;
            g_env.payload.device_manifest.capabilities.buttons = true;
            g_env.payload.device_manifest.capabilities.sensors = true;
            g_env.payload.device_manifest.capabilities.camera = false;
            g_env.payload.device_manifest.capabilities.offline_queue = true;
            g_env.payload.device_manifest.has_guide = true;
            break;
        case BBP_MSG_TURN_START:
            ok = copy_cstr("turn_id", g_env.payload.turn_start.turn_id, sizeof(g_env.payload.turn_start.turn_id), "turn-001") &&
                 copy_cstr("bot_id", g_env.payload.turn_start.bot_id, sizeof(g_env.payload.turn_start.bot_id), "grok-bot");
            g_env.payload.turn_start.modality = BBP_MODALITY_VOICE;
            g_env.payload.turn_start.has_bot_id = true;
            break;
        case BBP_MSG_TURN_AUDIO:
            ok = copy_cstr("turn_id", g_env.payload.turn_audio.turn_id, sizeof(g_env.payload.turn_audio.turn_id), "turn-001") &&
                 copy_cstr("data_b64", g_env.payload.turn_audio.data_b64, sizeof(g_env.payload.turn_audio.data_b64), "AQIDBA==");
            g_env.payload.turn_audio.seq = 0U;
            g_env.payload.turn_audio.encoding = BBP_CODEC_OPUS;
            g_env.payload.turn_audio.has_data_b64 = true;
            break;
        case BBP_MSG_TURN_TEXT:
            ok = copy_cstr("turn_id", g_env.payload.turn_text.turn_id, sizeof(g_env.payload.turn_text.turn_id), "turn-002") &&
                 copy_cstr("text", g_env.payload.turn_text.text, sizeof(g_env.payload.turn_text.text), "查看今日日程");
            g_env.payload.turn_text.role = BBP_ROLE_USER;
            break;
        case BBP_MSG_TURN_END:
            ok = copy_cstr("turn_id", g_env.payload.turn_end.turn_id, sizeof(g_env.payload.turn_end.turn_id), "turn-001");
            g_env.payload.turn_end.reason = BBP_TURN_END_BUTTON_RELEASED;
            g_env.payload.turn_end.total_audio_frames = 12U;
            break;
        case BBP_MSG_TURN_CANCEL:
            ok = copy_cstr("turn_id", g_env.payload.turn_cancel.turn_id, sizeof(g_env.payload.turn_cancel.turn_id), "turn-002");
            g_env.payload.turn_cancel.reason = BBP_CANCEL_USER_INTERRUPT;
            break;
        case BBP_MSG_TURN_ACK:
            ok = copy_cstr("turn_id", g_env.payload.turn_ack.turn_id, sizeof(g_env.payload.turn_ack.turn_id), "turn-001") &&
                 copy_cstr("task_id", g_env.payload.turn_ack.task_id, sizeof(g_env.payload.turn_ack.task_id), "task-001") &&
                 copy_cstr("bot_id", g_env.payload.turn_ack.bot_id, sizeof(g_env.payload.turn_ack.bot_id), "grok-bot");
            g_env.payload.turn_ack.accepted = true;
            g_env.payload.turn_ack.state = BBP_STATE_THINKING;
            break;
        case BBP_MSG_TURN_DELTA:
            ok = copy_cstr("turn_id", g_env.payload.turn_delta.turn_id, sizeof(g_env.payload.turn_delta.turn_id), "turn-001") &&
                 copy_cstr("text_delta", g_env.payload.turn_delta.text_delta, sizeof(g_env.payload.turn_delta.text_delta), "架构评审");
            g_env.payload.turn_delta.final_chunk = false;
            break;
        case BBP_MSG_TURN_DONE:
            ok = copy_cstr("turn_id", g_env.payload.turn_done.turn_id, sizeof(g_env.payload.turn_done.turn_id), "turn-001") &&
                 copy_cstr("final_text", g_env.payload.turn_done.final_text, sizeof(g_env.payload.turn_done.final_text), "架构评审完成。");
            g_env.payload.turn_done.has_final_text = true;
            g_env.payload.turn_done.finish_reason = BBP_FINISH_COMPLETED;
            break;
        case BBP_MSG_BOT_SWITCH:
            g_env.payload.bot_switch.direction = BBP_SWITCH_REQUEST;
            g_env.payload.bot_switch.has_target_bot_id = true;
            ok = copy_cstr("target_bot_id", g_env.payload.bot_switch.target_bot_id, sizeof(g_env.payload.bot_switch.target_bot_id), "bytedance-xiaodou");
            break;
        case BBP_MSG_UI_CARD:
            ok = copy_cstr("card_id", g_env.payload.ui_card.card_id, sizeof(g_env.payload.ui_card.card_id), "card-01") &&
                 copy_cstr("title", g_env.payload.ui_card.title, sizeof(g_env.payload.ui_card.title), "会议提醒") &&
                 copy_cstr("body", g_env.payload.ui_card.body, sizeof(g_env.payload.ui_card.body), "十五分钟后开会。") &&
                 copy_cstr("actions[0].action_id", g_env.payload.ui_card.actions[0].action_id, sizeof(g_env.payload.ui_card.actions[0].action_id), "ack") &&
                 copy_cstr("actions[0].label", g_env.payload.ui_card.actions[0].label, sizeof(g_env.payload.ui_card.actions[0].label), "收到");
            g_env.payload.ui_card.urgency = BBP_URGENCY_NORMAL;
            g_env.payload.ui_card.ttl_seconds = 120U;
            g_env.payload.ui_card.has_actions = true;
            g_env.payload.ui_card.action_count = 1U;
            break;
        case BBP_MSG_UI_STATE:
            g_env.payload.ui_state.has_card_id = true;
            g_env.payload.ui_state.state = BBP_UI_INTERACTED;
            g_env.payload.ui_state.has_selected_action_id = true;
            ok = copy_cstr("card_id", g_env.payload.ui_state.card_id, sizeof(g_env.payload.ui_state.card_id), "card-01") &&
                 copy_cstr("selected_action_id", g_env.payload.ui_state.selected_action_id, sizeof(g_env.payload.ui_state.selected_action_id), "ack");
            break;
        case BBP_MSG_APPROVAL_REQUEST:
            ok = copy_cstr("approval_id", g_env.payload.approval_request.approval_id, sizeof(g_env.payload.approval_request.approval_id), "77777777-7777-4777-8777-777777777777") &&
                 copy_cstr("interaction_id", g_env.payload.approval_request.interaction_id, sizeof(g_env.payload.approval_request.interaction_id), "88888888-8888-4888-8888-888888888888") &&
                 copy_cstr("nonce_token", g_env.payload.approval_request.nonce_token, sizeof(g_env.payload.approval_request.nonce_token), "bb_nonce_once_abcdef0123456789abcdef0123456789") &&
                 copy_cstr("bot_id", g_env.payload.approval_request.bot_id, sizeof(g_env.payload.approval_request.bot_id), "grok-bot") &&
                 copy_cstr("action", g_env.payload.approval_request.action, sizeof(g_env.payload.approval_request.action), "send_message") &&
                 copy_cstr("title", g_env.payload.approval_request.title, sizeof(g_env.payload.approval_request.title), "确认发送") &&
                 copy_cstr("summary", g_env.payload.approval_request.summary, sizeof(g_env.payload.approval_request.summary), "向群组发送消息") &&
                 copy_cstr("options[0]", g_env.payload.approval_request.options[0], sizeof(g_env.payload.approval_request.options[0]), "确认放行") &&
                 copy_cstr("options[1]", g_env.payload.approval_request.options[1], sizeof(g_env.payload.approval_request.options[1]), "拒绝执行");
            g_env.payload.approval_request.risk_level = BBP_RISK_MEDIUM;
            g_env.payload.approval_request.ttl_seconds = 60U;
            g_env.payload.approval_request.expires_at_ms = 1796335265000ULL;
            g_env.payload.approval_request.has_options = true;
            g_env.payload.approval_request.option_count = 2U;
            break;
        case BBP_MSG_APPROVAL_DECISION:
            ok = copy_cstr("approval_id", g_env.payload.approval_decision.approval_id, sizeof(g_env.payload.approval_decision.approval_id), "77777777-7777-4777-8777-777777777777") &&
                 copy_cstr("interaction_id", g_env.payload.approval_decision.interaction_id, sizeof(g_env.payload.approval_decision.interaction_id), "88888888-8888-4888-8888-888888888888") &&
                 copy_cstr("nonce_token", g_env.payload.approval_decision.nonce_token, sizeof(g_env.payload.approval_decision.nonce_token), "bb_nonce_once_abcdef0123456789abcdef0123456789");
            g_env.payload.approval_decision.decision = BBP_DECISION_APPROVE;
            g_env.payload.approval_decision.source = BBP_SOURCE_PHYSICAL_BUTTON;
            g_env.payload.approval_decision.decided_at_ms = 1796335210000ULL;
            break;
        case BBP_MSG_DEVICE_INVOKE:
            ok = copy_cstr("invoke_id", g_env.payload.device_invoke.invoke_id, sizeof(g_env.payload.device_invoke.invoke_id), "inv-001") &&
                 copy_cstr("command", g_env.payload.device_invoke.command, sizeof(g_env.payload.device_invoke.command), "device.led_blink") &&
                 copy_cstr("params_json", g_env.payload.device_invoke.params_json, sizeof(g_env.payload.device_invoke.params_json), "{\"color\":\"amber\",\"times\":2}");
            g_env.payload.device_invoke.timeout_ms = 5000U;
            break;
        case BBP_MSG_DEVICE_RESULT:
            ok = copy_cstr("invoke_id", g_env.payload.device_result.invoke_id, sizeof(g_env.payload.device_result.invoke_id), "inv-001") &&
                 copy_cstr("payload_json", g_env.payload.device_result.payload_json, sizeof(g_env.payload.device_result.payload_json), "{\"done\":true}");
            g_env.payload.device_result.ok = true;
            g_env.payload.device_result.has_payload = true;
            break;
        default:
            break;
        }
        if (!ok) {
            return 2;
        }

        err = bbp_envelope_encode(&g_env, g_json_buf, sizeof(g_json_buf), &out_len);
        if (err != BBP_OK) {
            fprintf(stderr, "编码原语 %lu 失败: %s\n", (unsigned long)t, bbp_err_str(err));
            return 1;
        }
        printf("%s\n", g_json_buf);
    }
    return 0;
}

static int cmd_validate_envelope(int argc, char **argv) {
    size_t total = 0U;
    size_t n = 0U;
    bbp_err_t err = BBP_OK;

    if (argc > 2) {
        fprintf(stderr, "子命令 %s 不接受额外参数: %s\n", argv[1], argv[2]);
        return 2;
    }

    while (total < sizeof(g_stdin_buf) - 1U) {
        n = fread(g_stdin_buf + total, 1U, sizeof(g_stdin_buf) - 1U - total, stdin);
        if (n == 0U) {
            break;
        }
        total += n;
    }
    if (ferror(stdin)) {
        fprintf(stderr, "读取标准输入失败\n");
        return 2;
    }
    /* 若缓冲区已满且标准输入仍有剩余字节，必须立即报错拒绝，禁止截断放行 */
    if (total == sizeof(g_stdin_buf) - 1U && fgetc(stdin) != EOF) {
        fprintf(stderr, "输入超出 CLI 缓冲区上限 (%lu 字节)\n", (unsigned long)(sizeof(g_stdin_buf) - 1U));
        return 2;
    }
    if (ferror(stdin)) {
        fprintf(stderr, "读取标准输入失败\n");
        return 2;
    }
    g_stdin_buf[total] = '\0';

    err = bbp_envelope_decode(g_stdin_buf, total, &g_env);
    if (err != BBP_OK) {
        fprintf(stderr, "校验失败 (%d): %s\n", (int)err, bbp_err_str(err));
        return 1;
    }
    printf("{\"valid\":true,\"type\":\"%s\",\"id\":\"%s\",\"seq\":%llu}\n",
           bbp_msg_type_to_str(g_env.type),
           g_env.id,
           (unsigned long long)g_env.seq);
    return 0;
}

static int cmd_decode_audio_header(int argc, char **argv) {
    uint8_t raw[BBP_AUDIO_HEADER_SIZE];
    bbp_audio_header_t hdr;
    size_t i = 0U;
    bbp_err_t err = BBP_OK;

    if (argc < 3) {
        fprintf(stderr, "需要 32 位十六进制帧头参数\n");
        return 2;
    }
    if (argc > 3) {
        fprintf(stderr, "decode-audio-header 未知选项或多余参数: %s\n", argv[3]);
        return 2;
    }
    if (strlen(argv[2]) != 32U) {
        fprintf(stderr, "需要 32 位十六进制帧头参数\n");
        return 2;
    }
    for (i = 0U; i < BBP_AUDIO_HEADER_SIZE; i++) {
        int hi = hex_nibble(argv[2][i * 2U]);
        int lo = hex_nibble(argv[2][i * 2U + 1U]);
        if (hi < 0 || lo < 0) {
            fprintf(stderr, "非法十六进制字符\n");
            return 2;
        }
        raw[i] = (uint8_t)((hi << 4) | lo);
    }
    err = bbp_audio_header_unpack(raw, &hdr);
    if (err != BBP_OK) {
        fprintf(stderr, "解包失败 (%d): %s\n", (int)err, bbp_err_str(err));
        return 1;
    }
    printf("{\"magic\":\"BB\",\"version\":%u,\"flags\":{\"end_of_stream\":%s,\"offline_replay\":%s,\"reserved_bits\":0},\"codec\":\"%s\",\"sample_rate_hz\":%lu,\"channels\":%u,\"frame_ms\":%u,\"payload_len\":%u,\"seq\":%lu,\"timestamp_ms\":%lu}\n",
           (unsigned)hdr.version,
           hdr.end_of_stream ? "true" : "false",
           hdr.offline_replay ? "true" : "false",
           bbp_audio_codec_to_str(hdr.codec),
           (unsigned long)hdr.sample_rate_hz,
           (unsigned)hdr.channels,
           (unsigned)hdr.frame_ms,
           (unsigned)hdr.payload_len,
           (unsigned long)hdr.seq,
           (unsigned long)hdr.timestamp_ms);
    return 0;
}

static int cmd_emit_audio_header(int argc, char **argv) {
    bbp_audio_header_t hdr;
    uint8_t raw[BBP_AUDIO_HEADER_SIZE];
    int i = 0;
    size_t k = 0U;
    bbp_err_t err = BBP_OK;

    memset(&hdr, 0, sizeof(hdr));
    hdr.version = BBP_AUDIO_VERSION_1;
    hdr.codec = BBP_CODEC_OPUS;
    hdr.sample_rate_hz = 16000U;
    hdr.channels = 1U;
    hdr.frame_ms = 20U;
    hdr.payload_len = 80U;
    hdr.seq = 0U;
    hdr.timestamp_ms = 0U;

    for (i = 2; i < argc; i++) {
        if (strcmp(argv[i], "--codec") == 0) {
            const char *c = NULL;
            if (i + 1 >= argc) {
                fprintf(stderr, "选项 %s 缺少参数值\n", argv[i]);
                return 2;
            }
            c = argv[++i];
            if (bbp_audio_codec_from_str(c, strlen(c), &hdr.codec) != BBP_OK) {
                fprintf(stderr, "不支持的音频编码格式: %s\n", c);
                return 2;
            }
        } else if (strcmp(argv[i], "--rate") == 0) {
            if (i + 1 >= argc) {
                fprintf(stderr, "选项 %s 缺少参数值\n", argv[i]);
                return 2;
            }
            if (!parse_u32_flag("--rate", argv[++i], &hdr.sample_rate_hz)) {
                return 2;
            }
        } else if (strcmp(argv[i], "--channels") == 0) {
            if (i + 1 >= argc) {
                fprintf(stderr, "选项 %s 缺少参数值\n", argv[i]);
                return 2;
            }
            if (!parse_u8_flag("--channels", argv[++i], &hdr.channels)) {
                return 2;
            }
        } else if (strcmp(argv[i], "--frame-ms") == 0) {
            if (i + 1 >= argc) {
                fprintf(stderr, "选项 %s 缺少参数值\n", argv[i]);
                return 2;
            }
            if (!parse_u8_flag("--frame-ms", argv[++i], &hdr.frame_ms)) {
                return 2;
            }
        } else if (strcmp(argv[i], "--payload-len") == 0) {
            if (i + 1 >= argc) {
                fprintf(stderr, "选项 %s 缺少参数值\n", argv[i]);
                return 2;
            }
            if (!parse_u16_flag("--payload-len", argv[++i], &hdr.payload_len)) {
                return 2;
            }
        } else if (strcmp(argv[i], "--seq") == 0) {
            if (i + 1 >= argc) {
                fprintf(stderr, "选项 %s 缺少参数值\n", argv[i]);
                return 2;
            }
            if (!parse_u32_flag("--seq", argv[++i], &hdr.seq)) {
                return 2;
            }
        } else if (strcmp(argv[i], "--ts-ms") == 0) {
            if (i + 1 >= argc) {
                fprintf(stderr, "选项 %s 缺少参数值\n", argv[i]);
                return 2;
            }
            if (!parse_u32_flag("--ts-ms", argv[++i], &hdr.timestamp_ms)) {
                return 2;
            }
        } else if (strcmp(argv[i], "--eos") == 0) {
            hdr.end_of_stream = true;
        } else if (strcmp(argv[i], "--offline") == 0) {
            hdr.offline_replay = true;
        } else {
            fprintf(stderr, "emit-audio-header 未知选项或多余参数: %s\n", argv[i]);
            return 2;
        }
    }

    err = bbp_audio_header_pack(&hdr, raw);
    if (err != BBP_OK) {
        fprintf(stderr, "打包失败 (%d): %s\n", (int)err, bbp_err_str(err));
        return 1;
    }
    for (k = 0U; k < BBP_AUDIO_HEADER_SIZE; k++) {
        printf("%02x", (unsigned)raw[k]);
    }
    printf("\n");
    return 0;
}

static int cmd_simulate_offline(int argc, char **argv) {
    size_t cap = 3U;
    size_t push_cnt = 5U;
    int i = 0;
    size_t idx = 0U;
    const bbp_queue_item_t *head_before = NULL;
    const bbp_queue_item_t *head_after = NULL;
    size_t acked = 0U;

    for (i = 2; i < argc; i++) {
        if (strcmp(argv[i], "--capacity") == 0) {
            if (i + 1 >= argc) {
                fprintf(stderr, "选项 %s 缺少参数值\n", argv[i]);
                return 2;
            }
            if (!parse_size_flag("--capacity", argv[++i], &cap)) {
                return 2;
            }
        } else if (strcmp(argv[i], "--push") == 0) {
            if (i + 1 >= argc) {
                fprintf(stderr, "选项 %s 缺少参数值\n", argv[i]);
                return 2;
            }
            if (!parse_size_flag("--push", argv[++i], &push_cnt)) {
                return 2;
            }
        } else {
            fprintf(stderr, "simulate-offline 未知选项或多余参数: %s\n", argv[i]);
            return 2;
        }
    }
    if (cap == 0U || cap > 16U) {
        fprintf(stderr, "容量必须在 1..16 之间\n");
        return 2;
    }

    if (bbp_client_init(&g_client, g_queue_slots, cap, "grok-bot") != BBP_OK) {
        return 1;
    }
    (void)bbp_client_set_online(&g_client, false);

    for (idx = 0U; idx < push_cnt; idx++) {
        char msg_id[32];
        char turn_id[32];
        snprintf(msg_id, sizeof(msg_id), "off-%llu", (unsigned long long)idx);
        snprintf(turn_id, sizeof(turn_id), "turn-%llu", (unsigned long long)idx);
        (void)bbp_client_queue_turn_start(&g_client,
                                          &g_env,
                                          g_json_buf,
                                          sizeof(g_json_buf),
                                          msg_id,
                                          turn_id,
                                          BBP_MODALITY_VOICE,
                                          1796335200000ULL + (uint64_t)idx * 100ULL);
    }

    (void)bbp_client_set_online(&g_client, true);
    /* 模拟吐出队头后掉线重连：未确认队头必须保留可重发 */
    if (bbp_queue_peek_for_send(&g_client.queue, &head_before) != BBP_OK) {
        return 1;
    }
    (void)bbp_client_set_online(&g_client, false);
    (void)bbp_client_set_online(&g_client, true);
    if (bbp_queue_peek_for_send(&g_client.queue, &head_after) != BBP_OK) {
        return 1;
    }
    if (head_before->seq != head_after->seq) {
        return 1;
    }
    (void)bbp_queue_ack_head(&g_client.queue);
    acked += 1U;

    while (bbp_queue_peek_for_send(&g_client.queue, &head_after) == BBP_OK) {
        (void)bbp_queue_ack_head(&g_client.queue);
        acked += 1U;
    }

    printf("{\"capacity\":%llu,\"pushed\":%llu,\"overflow_count\":%lu,\"acked\":%lu,\"remaining_count\":%lu,\"remaining_bytes\":%lu}\n",
           (unsigned long long)cap,
           (unsigned long long)push_cnt,
           (unsigned long)g_client.queue.overflow_count,
           (unsigned long)acked,
           (unsigned long)g_client.queue.count,
           (unsigned long)g_client.queue.used_bytes);
    return 0;
}

int main(int argc, char **argv) {
    if (argc < 2) {
        fprintf(stderr, "用法: bbp_cli <emit-manifest|emit-turn-start|emit-all-primitives|validate-envelope|emit-audio-header|decode-audio-header|simulate-offline>\n");
        return 2;
    }

    if (strcmp(argv[1], "emit-manifest") == 0) {
        return cmd_emit_manifest(argc, argv);
    }
    if (strcmp(argv[1], "emit-turn-start") == 0) {
        return cmd_emit_turn_start(argc, argv);
    }
    if (strcmp(argv[1], "emit-all-primitives") == 0) {
        return cmd_emit_all_primitives(argc, argv);
    }
    if (strcmp(argv[1], "validate-envelope") == 0) {
        return cmd_validate_envelope(argc, argv);
    }
    if (strcmp(argv[1], "emit-audio-header") == 0) {
        return cmd_emit_audio_header(argc, argv);
    }
    if (strcmp(argv[1], "decode-audio-header") == 0) {
        return cmd_decode_audio_header(argc, argv);
    }
    if (strcmp(argv[1], "simulate-offline") == 0) {
        return cmd_simulate_offline(argc, argv);
    }

    fprintf(stderr, "未知子命令: %s\n", argv[1]);
    return 2;
}
