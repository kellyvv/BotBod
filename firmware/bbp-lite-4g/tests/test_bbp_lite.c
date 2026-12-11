#include "bbp_lite/bbp_lite.h"

#include <stdio.h>
#include <stdlib.h>
#include <string.h>

static int g_tests_run = 0;
static int g_tests_failed = 0;

/* 全局静态测试工作区，遵循零大栈帧约束 */
static bbp_envelope_t g_env_in;
static bbp_envelope_t g_env_out;
static char g_buf[131072];
static char g_buf2[131072];
static char g_big_str[70000];
static char g_emoji_str[70000];
static bbp_queue_item_t g_slots[8];
static bbp_client_ctx_t g_client;

#define ASSERT_TRUE(cond)                                                               \
    do {                                                                                \
        if (!(cond)) {                                                                  \
            fprintf(stderr, "断言失败 %s:%d: %s\n", __FILE__, __LINE__, #cond);         \
            g_tests_failed += 1;                                                        \
            return;                                                                     \
        }                                                                               \
    } while (0)

#define ASSERT_EQ_INT(expected, actual)                                                 \
    do {                                                                                \
        long long _exp = (long long)(expected);                                         \
        long long _act = (long long)(actual);                                           \
        if (_exp != _act) {                                                             \
            fprintf(stderr, "断言失败 %s:%d: 期望 %lld 实际 %lld\n",                    \
                    __FILE__, __LINE__, _exp, _act);                                    \
            g_tests_failed += 1;                                                        \
            return;                                                                     \
        }                                                                               \
    } while (0)

#define ASSERT_EQ_STR(expected, actual)                                                 \
    do {                                                                                \
        if (strcmp((expected), (actual)) != 0) {                                        \
            fprintf(stderr, "断言失败 %s:%d: 期望 \"%s\" 实际 \"%s\"\n",                \
                    __FILE__, __LINE__, (expected), (actual));                          \
            g_tests_failed += 1;                                                        \
            return;                                                                     \
        }                                                                               \
    } while (0)

#define RUN_TEST(fn)                                                                    \
    do {                                                                                \
        int _before = g_tests_failed;                                                   \
        g_tests_run += 1;                                                               \
        fn();                                                                           \
        if (g_tests_failed == _before) {                                                \
            printf("[通过] %s\n", #fn);                                                 \
        } else {                                                                        \
            printf("[失败] %s\n", #fn);                                                 \
        }                                                                               \
    } while (0)

static void copy_str(char *dst, size_t cap, const char *src) {
    size_t len = strlen(src);
    if (len >= cap) {
        len = cap - 1U;
    }
    memcpy(dst, src, len);
    dst[len] = '\0';
}

static void parse_hex(const char *hex, uint8_t *out, size_t nbytes) {
    size_t i = 0U;
    for (i = 0U; i < nbytes; i++) {
        unsigned int byte_val = 0U;
        char tmp[3];
        tmp[0] = hex[i * 2U];
        tmp[1] = hex[i * 2U + 1U];
        tmp[2] = '\0';
        byte_val = (unsigned int)strtoul(tmp, NULL, 16);
        out[i] = (uint8_t)byte_val;
    }
}

static void test_all_16_primitives_roundtrip(void) {
    size_t len = 0U;

    /* 1. device.manifest */
    bbp_envelope_init(&g_env_in, BBP_MSG_DEVICE_MANIFEST);
    copy_str(g_env_in.id, sizeof(g_env_in.id), "env-001");
    g_env_in.ts = 1796335200000ULL;
    g_env_in.seq = 0ULL;
    copy_str(g_env_in.payload.device_manifest.node_id, sizeof(g_env_in.payload.device_manifest.node_id), "cat1-4g-badge-01");
    copy_str(g_env_in.payload.device_manifest.model_id, sizeof(g_env_in.payload.device_manifest.model_id), "esp32-4g-cat1");
    copy_str(g_env_in.payload.device_manifest.display_name, sizeof(g_env_in.payload.device_manifest.display_name), "随身蜂窝工牌");
    copy_str(g_env_in.payload.device_manifest.firmware_version, sizeof(g_env_in.payload.device_manifest.firmware_version), "1.0.0");
    g_env_in.payload.device_manifest.has_active_bot_id = true;
    copy_str(g_env_in.payload.device_manifest.active_bot_id, sizeof(g_env_in.payload.device_manifest.active_bot_id), "coze");
    g_env_in.payload.device_manifest.audio.codecs[0] = BBP_CODEC_OPUS;
    g_env_in.payload.device_manifest.audio.codecs[1] = BBP_CODEC_LC3;
    g_env_in.payload.device_manifest.audio.codec_count = 2U;
    g_env_in.payload.device_manifest.audio.sample_rates[0] = 16000U;
    g_env_in.payload.device_manifest.audio.sample_rate_count = 1U;
    g_env_in.payload.device_manifest.audio.frame_ms = 20U;
    g_env_in.payload.device_manifest.has_screen = true;
    g_env_in.payload.device_manifest.screen.has_screen = true;
    g_env_in.payload.device_manifest.screen.has_shape = true;
    g_env_in.payload.device_manifest.screen.shape = BBP_SCREEN_EPD;
    g_env_in.payload.device_manifest.screen.has_width = true;
    g_env_in.payload.device_manifest.screen.width = 200U;
    g_env_in.payload.device_manifest.screen.has_height = true;
    g_env_in.payload.device_manifest.screen.height = 200U;
    g_env_in.payload.device_manifest.capabilities.buttons = true;
    g_env_in.payload.device_manifest.capabilities.sensors = true;
    g_env_in.payload.device_manifest.capabilities.camera = false;
    g_env_in.payload.device_manifest.capabilities.offline_queue = true;
    g_env_in.payload.device_manifest.has_guide = true;
    copy_str(g_env_in.payload.device_manifest.guide, sizeof(g_env_in.payload.device_manifest.guide), "# 随身蜂窝工牌\n支持离线按键录音与墨水屏卡片。");
    ASSERT_EQ_INT(BBP_OK, bbp_envelope_encode(&g_env_in, g_buf, sizeof(g_buf), &len));
    ASSERT_EQ_INT(BBP_OK, bbp_envelope_decode(g_buf, len, &g_env_out));
    ASSERT_EQ_INT(BBP_MSG_DEVICE_MANIFEST, g_env_out.type);
    ASSERT_EQ_STR("cat1-4g-badge-01", g_env_out.payload.device_manifest.node_id);
    ASSERT_EQ_STR("coze", g_env_out.payload.device_manifest.active_bot_id);
    ASSERT_EQ_STR("# 随身蜂窝工牌\n支持离线按键录音与墨水屏卡片。", g_env_out.payload.device_manifest.guide);

    /* 2. turn.start */
    bbp_envelope_init(&g_env_in, BBP_MSG_TURN_START);
    copy_str(g_env_in.id, sizeof(g_env_in.id), "env-002");
    g_env_in.ts = 1796335201000ULL;
    g_env_in.seq = 1ULL;
    copy_str(g_env_in.payload.turn_start.turn_id, sizeof(g_env_in.payload.turn_start.turn_id), "turn-001");
    g_env_in.payload.turn_start.has_bot_id = true;
    copy_str(g_env_in.payload.turn_start.bot_id, sizeof(g_env_in.payload.turn_start.bot_id), "grok-bot");
    g_env_in.payload.turn_start.modality = BBP_MODALITY_VOICE;
    g_env_in.payload.turn_start.has_codec = true;
    g_env_in.payload.turn_start.codec = BBP_CODEC_OPUS;
    g_env_in.payload.turn_start.has_sample_rate = true;
    g_env_in.payload.turn_start.sample_rate = 16000U;
    g_env_in.payload.turn_start.has_offline_queued = true;
    g_env_in.payload.turn_start.offline_queued = true;
    g_env_in.payload.turn_start.has_queued_at_ms = true;
    g_env_in.payload.turn_start.queued_at_ms = 1796335200500ULL;
    ASSERT_EQ_INT(BBP_OK, bbp_envelope_encode(&g_env_in, g_buf, sizeof(g_buf), &len));
    ASSERT_EQ_INT(BBP_OK, bbp_envelope_decode(g_buf, len, &g_env_out));
    ASSERT_TRUE(g_env_out.payload.turn_start.offline_queued);
    ASSERT_EQ_INT(1796335200500ULL, g_env_out.payload.turn_start.queued_at_ms);

    /* 3. turn.audio */
    bbp_envelope_init(&g_env_in, BBP_MSG_TURN_AUDIO);
    copy_str(g_env_in.id, sizeof(g_env_in.id), "env-002a");
    g_env_in.ts = 1796335201200ULL;
    g_env_in.seq = 2ULL;
    copy_str(g_env_in.payload.turn_audio.turn_id, sizeof(g_env_in.payload.turn_audio.turn_id), "turn-001");
    g_env_in.payload.turn_audio.seq = 0U;
    g_env_in.payload.turn_audio.encoding = BBP_CODEC_OPUS;
    g_env_in.payload.turn_audio.has_data_b64 = true;
    copy_str(g_env_in.payload.turn_audio.data_b64, sizeof(g_env_in.payload.turn_audio.data_b64), "AQIDBG9wdXNfZnJhbWU=");
    ASSERT_EQ_INT(BBP_OK, bbp_envelope_encode(&g_env_in, g_buf, sizeof(g_buf), &len));
    ASSERT_EQ_INT(BBP_OK, bbp_envelope_decode(g_buf, len, &g_env_out));
    ASSERT_EQ_STR("AQIDBG9wdXNfZnJhbWU=", g_env_out.payload.turn_audio.data_b64);

    /* 4. turn.text（含 JSON 特殊字符转义） */
    bbp_envelope_init(&g_env_in, BBP_MSG_TURN_TEXT);
    copy_str(g_env_in.id, sizeof(g_env_in.id), "env-002b");
    g_env_in.ts = 1796335201500ULL;
    g_env_in.seq = 3ULL;
    copy_str(g_env_in.payload.turn_text.turn_id, sizeof(g_env_in.payload.turn_text.turn_id), "turn-002");
    copy_str(g_env_in.payload.turn_text.text, sizeof(g_env_in.payload.turn_text.text), "帮我查看\"今日天气\"与\\日程\n第2行");
    g_env_in.payload.turn_text.role = BBP_ROLE_USER;
    ASSERT_EQ_INT(BBP_OK, bbp_envelope_encode(&g_env_in, g_buf, sizeof(g_buf), &len));
    ASSERT_EQ_INT(BBP_OK, bbp_envelope_decode(g_buf, len, &g_env_out));
    ASSERT_EQ_STR("帮我查看\"今日天气\"与\\日程\n第2行", g_env_out.payload.turn_text.text);

    /* 5. turn.end */
    bbp_envelope_init(&g_env_in, BBP_MSG_TURN_END);
    copy_str(g_env_in.id, sizeof(g_env_in.id), "env-003");
    g_env_in.seq = 4ULL;
    copy_str(g_env_in.payload.turn_end.turn_id, sizeof(g_env_in.payload.turn_end.turn_id), "turn-001");
    g_env_in.payload.turn_end.reason = BBP_TURN_END_BUTTON_RELEASED;
    g_env_in.payload.turn_end.total_audio_frames = 25U;
    ASSERT_EQ_INT(BBP_OK, bbp_envelope_encode(&g_env_in, g_buf, sizeof(g_buf), &len));
    ASSERT_EQ_INT(BBP_OK, bbp_envelope_decode(g_buf, len, &g_env_out));
    ASSERT_EQ_INT(25ULL, g_env_out.payload.turn_end.total_audio_frames);

    /* 6. turn.cancel */
    bbp_envelope_init(&g_env_in, BBP_MSG_TURN_CANCEL);
    copy_str(g_env_in.id, sizeof(g_env_in.id), "env-003a");
    g_env_in.seq = 5ULL;
    copy_str(g_env_in.payload.turn_cancel.turn_id, sizeof(g_env_in.payload.turn_cancel.turn_id), "turn-002");
    g_env_in.payload.turn_cancel.reason = BBP_CANCEL_USER_INTERRUPT;
    ASSERT_EQ_INT(BBP_OK, bbp_envelope_encode(&g_env_in, g_buf, sizeof(g_buf), &len));
    ASSERT_EQ_INT(BBP_OK, bbp_envelope_decode(g_buf, len, &g_env_out));
    ASSERT_EQ_INT(BBP_CANCEL_USER_INTERRUPT, g_env_out.payload.turn_cancel.reason);

    /* 7. turn.ack */
    bbp_envelope_init(&g_env_in, BBP_MSG_TURN_ACK);
    copy_str(g_env_in.id, sizeof(g_env_in.id), "env-004");
    g_env_in.seq = 6ULL;
    copy_str(g_env_in.payload.turn_ack.turn_id, sizeof(g_env_in.payload.turn_ack.turn_id), "turn-001");
    g_env_in.payload.turn_ack.accepted = true;
    copy_str(g_env_in.payload.turn_ack.task_id, sizeof(g_env_in.payload.turn_ack.task_id), "task-001");
    g_env_in.payload.turn_ack.state = BBP_STATE_WAITING_APPROVAL;
    copy_str(g_env_in.payload.turn_ack.bot_id, sizeof(g_env_in.payload.turn_ack.bot_id), "grok-bot");
    ASSERT_EQ_INT(BBP_OK, bbp_envelope_encode(&g_env_in, g_buf, sizeof(g_buf), &len));
    ASSERT_EQ_INT(BBP_OK, bbp_envelope_decode(g_buf, len, &g_env_out));
    ASSERT_EQ_INT(BBP_STATE_WAITING_APPROVAL, g_env_out.payload.turn_ack.state);

    /* 8. turn.delta */
    bbp_envelope_init(&g_env_in, BBP_MSG_TURN_DELTA);
    copy_str(g_env_in.id, sizeof(g_env_in.id), "env-004a");
    g_env_in.seq = 7ULL;
    copy_str(g_env_in.payload.turn_delta.turn_id, sizeof(g_env_in.payload.turn_delta.turn_id), "turn-001");
    copy_str(g_env_in.payload.turn_delta.text_delta, sizeof(g_env_in.payload.turn_delta.text_delta), "今天下午三点有架构评审，");
    g_env_in.payload.turn_delta.final_chunk = false;
    ASSERT_EQ_INT(BBP_OK, bbp_envelope_encode(&g_env_in, g_buf, sizeof(g_buf), &len));
    ASSERT_EQ_INT(BBP_OK, bbp_envelope_decode(g_buf, len, &g_env_out));
    ASSERT_EQ_STR("今天下午三点有架构评审，", g_env_out.payload.turn_delta.text_delta);

    /* 9. turn.done（含 error 对象） */
    bbp_envelope_init(&g_env_in, BBP_MSG_TURN_DONE);
    copy_str(g_env_in.id, sizeof(g_env_in.id), "env-004b");
    g_env_in.seq = 8ULL;
    copy_str(g_env_in.payload.turn_done.turn_id, sizeof(g_env_in.payload.turn_done.turn_id), "turn-001");
    g_env_in.payload.turn_done.finish_reason = BBP_FINISH_ERROR;
    g_env_in.payload.turn_done.has_error = true;
    copy_str(g_env_in.payload.turn_done.error.code, sizeof(g_env_in.payload.turn_done.error.code), "UPSTREAM_TIMEOUT");
    copy_str(g_env_in.payload.turn_done.error.message, sizeof(g_env_in.payload.turn_done.error.message), "上游超时");
    ASSERT_EQ_INT(BBP_OK, bbp_envelope_encode(&g_env_in, g_buf, sizeof(g_buf), &len));
    ASSERT_EQ_INT(BBP_OK, bbp_envelope_decode(g_buf, len, &g_env_out));
    ASSERT_EQ_STR("UPSTREAM_TIMEOUT", g_env_out.payload.turn_done.error.code);

    /* 10. bot.switch (request 与 result) */
    bbp_envelope_init(&g_env_in, BBP_MSG_BOT_SWITCH);
    copy_str(g_env_in.id, sizeof(g_env_in.id), "env-005");
    g_env_in.seq = 9ULL;
    g_env_in.payload.bot_switch.direction = BBP_SWITCH_REQUEST;
    g_env_in.payload.bot_switch.has_target_bot_id = true;
    copy_str(g_env_in.payload.bot_switch.target_bot_id, sizeof(g_env_in.payload.bot_switch.target_bot_id), "bytedance-xiaodou");
    ASSERT_EQ_INT(BBP_OK, bbp_envelope_encode(&g_env_in, g_buf, sizeof(g_buf), &len));
    ASSERT_EQ_INT(BBP_OK, bbp_envelope_decode(g_buf, len, &g_env_out));
    ASSERT_EQ_STR("bytedance-xiaodou", g_env_out.payload.bot_switch.target_bot_id);

    bbp_envelope_init(&g_env_in, BBP_MSG_BOT_SWITCH);
    copy_str(g_env_in.id, sizeof(g_env_in.id), "env-005r");
    g_env_in.payload.bot_switch.direction = BBP_SWITCH_RESULT;
    g_env_in.payload.bot_switch.has_ok = true;
    g_env_in.payload.bot_switch.ok = true;
    g_env_in.payload.bot_switch.has_active_bot_id = true;
    copy_str(g_env_in.payload.bot_switch.active_bot_id, sizeof(g_env_in.payload.bot_switch.active_bot_id), "bytedance-xiaodou");
    g_env_in.payload.bot_switch.has_previous_bot_id = true;
    copy_str(g_env_in.payload.bot_switch.previous_bot_id, sizeof(g_env_in.payload.bot_switch.previous_bot_id), "grok-bot");
    ASSERT_EQ_INT(BBP_OK, bbp_envelope_encode(&g_env_in, g_buf, sizeof(g_buf), &len));
    ASSERT_EQ_INT(BBP_OK, bbp_envelope_decode(g_buf, len, &g_env_out));
    ASSERT_TRUE(g_env_out.payload.bot_switch.ok);

    /* 11. ui.card */
    bbp_envelope_init(&g_env_in, BBP_MSG_UI_CARD);
    copy_str(g_env_in.id, sizeof(g_env_in.id), "env-006");
    copy_str(g_env_in.payload.ui_card.card_id, sizeof(g_env_in.payload.ui_card.card_id), "card-01");
    copy_str(g_env_in.payload.ui_card.title, sizeof(g_env_in.payload.ui_card.title), "会议提醒");
    copy_str(g_env_in.payload.ui_card.body, sizeof(g_env_in.payload.ui_card.body), "15 分钟后开始架构评审。");
    g_env_in.payload.ui_card.urgency = BBP_URGENCY_NORMAL;
    g_env_in.payload.ui_card.ttl_seconds = 120U;
    g_env_in.payload.ui_card.has_actions = true;
    g_env_in.payload.ui_card.action_count = 1U;
    copy_str(g_env_in.payload.ui_card.actions[0].action_id, sizeof(g_env_in.payload.ui_card.actions[0].action_id), "ack");
    copy_str(g_env_in.payload.ui_card.actions[0].label, sizeof(g_env_in.payload.ui_card.actions[0].label), "收到");
    ASSERT_EQ_INT(BBP_OK, bbp_envelope_encode(&g_env_in, g_buf, sizeof(g_buf), &len));
    ASSERT_EQ_INT(BBP_OK, bbp_envelope_decode(g_buf, len, &g_env_out));
    ASSERT_EQ_STR("收到", g_env_out.payload.ui_card.actions[0].label);

    /* 12. ui.state */
    bbp_envelope_init(&g_env_in, BBP_MSG_UI_STATE);
    copy_str(g_env_in.id, sizeof(g_env_in.id), "env-006a");
    g_env_in.payload.ui_state.has_card_id = true;
    copy_str(g_env_in.payload.ui_state.card_id, sizeof(g_env_in.payload.ui_state.card_id), "card-01");
    g_env_in.payload.ui_state.state = BBP_UI_INTERACTED;
    g_env_in.payload.ui_state.has_selected_action_id = true;
    copy_str(g_env_in.payload.ui_state.selected_action_id, sizeof(g_env_in.payload.ui_state.selected_action_id), "ack");
    ASSERT_EQ_INT(BBP_OK, bbp_envelope_encode(&g_env_in, g_buf, sizeof(g_buf), &len));
    ASSERT_EQ_INT(BBP_OK, bbp_envelope_decode(g_buf, len, &g_env_out));
    ASSERT_EQ_INT(BBP_UI_INTERACTED, g_env_out.payload.ui_state.state);

    /* 12b. ui.state(state="idle") 归位空闲态编解码 */
    bbp_envelope_init(&g_env_in, BBP_MSG_UI_STATE);
    copy_str(g_env_in.id, sizeof(g_env_in.id), "env-006b");
    g_env_in.payload.ui_state.has_widget_id = true;
    copy_str(g_env_in.payload.ui_state.widget_id, sizeof(g_env_in.payload.ui_state.widget_id), "terminal_state");
    g_env_in.payload.ui_state.state = BBP_UI_IDLE;
    ASSERT_EQ_INT(BBP_OK, bbp_envelope_encode(&g_env_in, g_buf, sizeof(g_buf), &len));
    ASSERT_EQ_INT(BBP_OK, bbp_envelope_decode(g_buf, len, &g_env_out));
    ASSERT_EQ_INT(BBP_UI_IDLE, g_env_out.payload.ui_state.state);
    ASSERT_EQ_STR("terminal_state", g_env_out.payload.ui_state.widget_id);

    /* 13. approval.request */
    bbp_envelope_init(&g_env_in, BBP_MSG_APPROVAL_REQUEST);
    copy_str(g_env_in.id, sizeof(g_env_in.id), "env-007");
    copy_str(g_env_in.payload.approval_request.approval_id, sizeof(g_env_in.payload.approval_request.approval_id), "77777777-7777-4777-8777-777777777777");
    copy_str(g_env_in.payload.approval_request.interaction_id, sizeof(g_env_in.payload.approval_request.interaction_id), "88888888-8888-4888-8888-888888888888");
    copy_str(g_env_in.payload.approval_request.nonce_token, sizeof(g_env_in.payload.approval_request.nonce_token), "bb_nonce_once_abcdef0123456789abcdef0123456789");
    copy_str(g_env_in.payload.approval_request.bot_id, sizeof(g_env_in.payload.approval_request.bot_id), "grok-bot");
    copy_str(g_env_in.payload.approval_request.action, sizeof(g_env_in.payload.approval_request.action), "send_message");
    copy_str(g_env_in.payload.approval_request.title, sizeof(g_env_in.payload.approval_request.title), "确认发送消息");
    copy_str(g_env_in.payload.approval_request.summary, sizeof(g_env_in.payload.approval_request.summary), "向工作群发送今日进展通报");
    g_env_in.payload.approval_request.risk_level = BBP_RISK_MEDIUM;
    g_env_in.payload.approval_request.ttl_seconds = 60U;
    g_env_in.payload.approval_request.expires_at_ms = 1796335265000ULL;
    g_env_in.payload.approval_request.has_options = true;
    g_env_in.payload.approval_request.option_count = 2U;
    copy_str(g_env_in.payload.approval_request.options[0], sizeof(g_env_in.payload.approval_request.options[0]), "确认放行");
    copy_str(g_env_in.payload.approval_request.options[1], sizeof(g_env_in.payload.approval_request.options[1]), "拒绝执行");
    ASSERT_EQ_INT(BBP_OK, bbp_envelope_encode(&g_env_in, g_buf, sizeof(g_buf), &len));
    ASSERT_EQ_INT(BBP_OK, bbp_envelope_decode(g_buf, len, &g_env_out));
    ASSERT_EQ_INT(2U, g_env_out.payload.approval_request.option_count);
    ASSERT_EQ_STR("拒绝执行", g_env_out.payload.approval_request.options[1]);

    /* 14. approval.decision */
    bbp_envelope_init(&g_env_in, BBP_MSG_APPROVAL_DECISION);
    copy_str(g_env_in.id, sizeof(g_env_in.id), "env-008");
    copy_str(g_env_in.payload.approval_decision.approval_id, sizeof(g_env_in.payload.approval_decision.approval_id), "77777777-7777-4777-8777-777777777777");
    copy_str(g_env_in.payload.approval_decision.interaction_id, sizeof(g_env_in.payload.approval_decision.interaction_id), "88888888-8888-4888-8888-888888888888");
    copy_str(g_env_in.payload.approval_decision.nonce_token, sizeof(g_env_in.payload.approval_decision.nonce_token), "bb_nonce_once_abcdef0123456789abcdef0123456789");
    g_env_in.payload.approval_decision.decision = BBP_DECISION_DENY;
    g_env_in.payload.approval_decision.source = BBP_SOURCE_TOUCH_SCREEN;
    g_env_in.payload.approval_decision.decided_at_ms = 1796335210000ULL;
    ASSERT_EQ_INT(BBP_OK, bbp_envelope_encode(&g_env_in, g_buf, sizeof(g_buf), &len));
    ASSERT_EQ_INT(BBP_OK, bbp_envelope_decode(g_buf, len, &g_env_out));
    ASSERT_EQ_INT(BBP_DECISION_DENY, g_env_out.payload.approval_decision.decision);

    /* 15. device.invoke */
    bbp_envelope_init(&g_env_in, BBP_MSG_DEVICE_INVOKE);
    copy_str(g_env_in.id, sizeof(g_env_in.id), "env-009");
    copy_str(g_env_in.payload.device_invoke.invoke_id, sizeof(g_env_in.payload.device_invoke.invoke_id), "inv-bbp-01");
    copy_str(g_env_in.payload.device_invoke.command, sizeof(g_env_in.payload.device_invoke.command), "device.led_blink");
    copy_str(g_env_in.payload.device_invoke.params_json, sizeof(g_env_in.payload.device_invoke.params_json), "{\"color\":\"amber\",\"times\":2}");
    g_env_in.payload.device_invoke.timeout_ms = 5000U;
    ASSERT_EQ_INT(BBP_OK, bbp_envelope_encode(&g_env_in, g_buf, sizeof(g_buf), &len));
    ASSERT_EQ_INT(BBP_OK, bbp_envelope_decode(g_buf, len, &g_env_out));
    ASSERT_EQ_STR("device.led_blink", g_env_out.payload.device_invoke.command);

    /* 16. device.result */
    bbp_envelope_init(&g_env_in, BBP_MSG_DEVICE_RESULT);
    copy_str(g_env_in.id, sizeof(g_env_in.id), "env-010");
    copy_str(g_env_in.payload.device_result.invoke_id, sizeof(g_env_in.payload.device_result.invoke_id), "inv-bbp-01");
    g_env_in.payload.device_result.ok = true;
    g_env_in.payload.device_result.has_payload = true;
    copy_str(g_env_in.payload.device_result.payload_json, sizeof(g_env_in.payload.device_result.payload_json), "{\"done\":true}");
    ASSERT_EQ_INT(BBP_OK, bbp_envelope_encode(&g_env_in, g_buf, sizeof(g_buf), &len));
    ASSERT_EQ_INT(BBP_OK, bbp_envelope_decode(g_buf, len, &g_env_out));
    ASSERT_TRUE(g_env_out.payload.device_result.ok);
}

static void test_reordered_keys_and_unknown_extensions(void) {
    /* payload 位于 type/version 之前，且含深层未知扩展字段和 UTF-16 代理对转义 */
    const char *json =
        "{"
        "\"id\":\"env-reordered\","
        "\"payload\":{\"turn_id\":\"turn-x\",\"text\":\"表情\\uD83D\\uDE00正常\",\"role\":\"user\",\"x_nested\":{\"a\":[1,true,null,-3.5e+2]}},"
        "\"seq\":42,"
        "\"ts\":1796335200000,"
        "\"future_ext_hint\":\"ignored-by-v1\","
        "\"type\":\"turn.text\","
        "\"version\":\"1.0\""
        "}";

    ASSERT_EQ_INT(BBP_OK, bbp_envelope_decode(json, strlen(json), &g_env_out));
    ASSERT_EQ_INT(BBP_MSG_TURN_TEXT, g_env_out.type);
    ASSERT_EQ_STR("env-reordered", g_env_out.id);
    ASSERT_EQ_STR("表情\xF0\x9F\x98\x80正常", g_env_out.payload.turn_text.text);
}

static void test_utf8_byte_limit_cjk_oversize(void) {
    size_t i = 0U;
    size_t pos = 0U;

    /* 构造 1400 个汉字（4200 UTF-8 字节 > 4096 字节上限） */
    for (i = 0U; i < 1400U; i++) {
        g_big_str[pos++] = (char)0xE4;
        g_big_str[pos++] = (char)0xB8;
        g_big_str[pos++] = (char)0xAD;
    }
    g_big_str[pos] = '\0';

    snprintf(g_buf, sizeof(g_buf),
             "{\"version\":\"1.0\",\"type\":\"device.manifest\",\"id\":\"env-001\","
             "\"ts\":1796335200000,\"seq\":0,\"payload\":{"
             "\"node_id\":\"n1\",\"model_id\":\"m1\",\"display_name\":\"d1\",\"firmware_version\":\"1.0\","
             "\"audio\":{\"codecs\":[\"opus\"],\"sample_rates\":[16000],\"frame_ms\":20},"
             "\"capabilities\":{\"buttons\":true,\"sensors\":true,\"camera\":false,\"offline_queue\":true},"
             "\"guide\":\"%s\"}}",
             g_big_str);
    ASSERT_EQ_INT(BBP_ERR_UTF8_TOO_LONG, bbp_envelope_decode(g_buf, strlen(g_buf), &g_env_out));

    /* ui.card 按钮标签超 191 UTF-8 字节也必须拦截（64 个汉字 = 192 字节） */
    pos = 0U;
    for (i = 0U; i < 64U; i++) {
        g_big_str[pos++] = (char)0xE6;
        g_big_str[pos++] = (char)0xB5;
        g_big_str[pos++] = (char)0x8B;
    }
    g_big_str[pos] = '\0';

    snprintf(g_buf, sizeof(g_buf),
             "{\"version\":\"1.0\",\"type\":\"ui.card\",\"id\":\"c1\","
             "\"ts\":1,\"seq\":1,\"payload\":{"
             "\"card_id\":\"c1\",\"title\":\"t\",\"body\":\"b\",\"urgency\":\"low\",\"ttl_seconds\":10,"
             "\"actions\":[{\"action_id\":\"a1\",\"label\":\"%s\"}]}}",
             g_big_str);
    ASSERT_EQ_INT(BBP_ERR_UTF8_TOO_LONG, bbp_envelope_decode(g_buf, strlen(g_buf), &g_env_out));

    /* approval.request options 超 191 字节拦截 */
    snprintf(g_buf, sizeof(g_buf),
             "{\"version\":\"1.0\",\"type\":\"approval.request\",\"id\":\"a1\","
             "\"ts\":1,\"seq\":1,\"payload\":{"
             "\"approval_id\":\"77777777-7777-4777-8777-777777777777\","
             "\"interaction_id\":\"88888888-8888-4888-8888-888888888888\","
             "\"nonce_token\":\"bb_nonce_once_abcdef0123456789abcdef0123456789\","
             "\"bot_id\":\"grok-bot\",\"action\":\"act\",\"title\":\"t\",\"summary\":\"s\","
             "\"risk_level\":\"low\",\"ttl_seconds\":30,\"expires_at_ms\":99999,"
             "\"options\":[\"%s\",\"拒绝\"]}}",
             g_big_str);
    ASSERT_EQ_INT(BBP_ERR_UTF8_TOO_LONG, bbp_envelope_decode(g_buf, strlen(g_buf), &g_env_out));
}

static void test_json_adversarial_and_recovery(void) {
    /* 1. 空串与截断 JSON */
    ASSERT_EQ_INT(BBP_ERR_INVALID_ARG, bbp_envelope_decode("", 0U, &g_env_out));
    ASSERT_EQ_INT(BBP_ERR_INVALID_JSON, bbp_envelope_decode("{", 1U, &g_env_out));
    ASSERT_EQ_INT(BBP_ERR_INVALID_JSON, bbp_envelope_decode("{\"version\":\"1.0\",\"ty", 19U, &g_env_out));

    /* 2. 尾随非空白垃圾 */
    {
        const char *trailing = "{\"version\":\"1.0\",\"type\":\"turn.cancel\",\"id\":\"c1\",\"ts\":1,\"seq\":1,\"payload\":{\"turn_id\":\"t1\",\"reason\":\"abort\"}}xyz";
        ASSERT_EQ_INT(BBP_ERR_INVALID_JSON, bbp_envelope_decode(trailing, strlen(trailing), &g_env_out));
    }

    /* 3. 孤立 UTF-16 代理项 */
    {
        const char *lone_hi = "{\"version\":\"1.0\",\"type\":\"turn.text\",\"id\":\"c1\",\"ts\":1,\"seq\":1,\"payload\":{\"turn_id\":\"t1\",\"text\":\"\\uD800\",\"role\":\"user\"}}";
        const char *lone_lo = "{\"version\":\"1.0\",\"type\":\"turn.text\",\"id\":\"c1\",\"ts\":1,\"seq\":1,\"payload\":{\"turn_id\":\"t1\",\"text\":\"\\uDC00\",\"role\":\"user\"}}";
        ASSERT_EQ_INT(BBP_ERR_INVALID_JSON, bbp_envelope_decode(lone_hi, strlen(lone_hi), &g_env_out));
        ASSERT_EQ_INT(BBP_ERR_INVALID_JSON, bbp_envelope_decode(lone_lo, strlen(lone_lo), &g_env_out));
    }

    /* 4. 嵌套深度超限（20 层 > 16） */
    {
        const char *deep =
            "{\"version\":\"1.0\",\"type\":\"turn.cancel\",\"id\":\"c1\",\"ts\":1,\"seq\":1,"
            "\"payload\":{\"turn_id\":\"t1\",\"reason\":\"abort\","
            "\"x\":[[[[[[[[[[[[[[[[[[[1]]]]]]]]]]]]]]]]]]]}}";
        ASSERT_EQ_INT(BBP_ERR_INVALID_JSON, bbp_envelope_decode(deep, strlen(deep), &g_env_out));
    }

    /* 5. uint64_t 溢出与前导零数字 */
    {
        const char *overflow = "{\"version\":\"1.0\",\"type\":\"turn.cancel\",\"id\":\"c1\",\"ts\":18446744073709551616,\"seq\":1,\"payload\":{\"turn_id\":\"t1\",\"reason\":\"abort\"}}";
        const char *lead_zero = "{\"version\":\"1.0\",\"type\":\"turn.cancel\",\"id\":\"c1\",\"ts\":012,\"seq\":1,\"payload\":{\"turn_id\":\"t1\",\"reason\":\"abort\"}}";
        ASSERT_EQ_INT(BBP_ERR_INVALID_JSON, bbp_envelope_decode(overflow, strlen(overflow), &g_env_out));
        ASSERT_EQ_INT(BBP_ERR_INVALID_JSON, bbp_envelope_decode(lead_zero, strlen(lead_zero), &g_env_out));
    }

    /* 6. 官方负向：错版本、缺 turn_id、过短 nonce_token、旧错误枚举 reject */
    {
        const char *bad_ver = "{\"version\":\"2.0\",\"type\":\"turn.cancel\",\"id\":\"c1\",\"ts\":1,\"seq\":1,\"payload\":{\"turn_id\":\"t1\",\"reason\":\"abort\"}}";
        const char *miss_tid = "{\"version\":\"1.0\",\"type\":\"turn.text\",\"id\":\"c1\",\"ts\":1,\"seq\":1,\"payload\":{\"text\":\"hi\",\"role\":\"user\"}}";
        const char *short_nonce = "{\"version\":\"1.0\",\"type\":\"approval.decision\",\"id\":\"e8\",\"ts\":1,\"seq\":1,\"payload\":{\"approval_id\":\"77777777-7777-4777-8777-777777777777\",\"interaction_id\":\"88888888-8888-4888-8888-888888888888\",\"nonce_token\":\"too_short\",\"decision\":\"approve\",\"source\":\"physical_button\",\"decided_at_ms\":1}}";
        const char *bad_dec = "{\"version\":\"1.0\",\"type\":\"approval.decision\",\"id\":\"e8\",\"ts\":1,\"seq\":1,\"payload\":{\"approval_id\":\"77777777-7777-4777-8777-777777777777\",\"interaction_id\":\"88888888-8888-4888-8888-888888888888\",\"nonce_token\":\"bb_nonce_once_abcdef0123456789abcdef0123456789\",\"decision\":\"reject\",\"source\":\"physical_button\",\"decided_at_ms\":1}}";
        ASSERT_EQ_INT(BBP_ERR_SCHEMA_MISMATCH, bbp_envelope_decode(bad_ver, strlen(bad_ver), &g_env_out));
        ASSERT_EQ_INT(BBP_ERR_SCHEMA_MISMATCH, bbp_envelope_decode(miss_tid, strlen(miss_tid), &g_env_out));
        ASSERT_EQ_INT(BBP_ERR_SCHEMA_MISMATCH, bbp_envelope_decode(short_nonce, strlen(short_nonce), &g_env_out));
        ASSERT_EQ_INT(BBP_ERR_SCHEMA_MISMATCH, bbp_envelope_decode(bad_dec, strlen(bad_dec), &g_env_out));
    }

    /* 7. 状态机恢复验证：全部失败后立即可正常解析合法帧 */
    {
        const char *valid = "{\"version\":\"1.0\",\"type\":\"turn.cancel\",\"id\":\"ok-after-err\",\"ts\":100,\"seq\":2,\"payload\":{\"turn_id\":\"t1\",\"reason\":\"abort\"}}";
        ASSERT_EQ_INT(BBP_OK, bbp_envelope_decode(valid, strlen(valid), &g_env_out));
        ASSERT_EQ_STR("ok-after-err", g_env_out.id);
    }
}

static void test_audio_header_and_frame_vectors(void) {
    uint8_t raw[BBP_AUDIO_HEADER_SIZE];
    uint8_t packed[BBP_AUDIO_HEADER_SIZE];
    uint8_t frame[BBP_AUDIO_HEADER_SIZE + 80U];
    uint8_t payload[80];
    bbp_audio_header_t hdr;
    const uint8_t *out_pl = NULL;
    size_t frame_len = 0U;

    /* 正例 1: opus_16k_mono_20ms */
    parse_hex("42421001011200500000000000000000", raw, 16U);
    ASSERT_EQ_INT(BBP_OK, bbp_audio_header_unpack(raw, &hdr));
    ASSERT_EQ_INT(1, hdr.version);
    ASSERT_TRUE(!hdr.end_of_stream && !hdr.offline_replay);
    ASSERT_EQ_INT(BBP_CODEC_OPUS, hdr.codec);
    ASSERT_EQ_INT(16000U, hdr.sample_rate_hz);
    ASSERT_EQ_INT(1U, hdr.channels);
    ASSERT_EQ_INT(20U, hdr.frame_ms);
    ASSERT_EQ_INT(80U, hdr.payload_len);
    ASSERT_EQ_INT(BBP_OK, bbp_audio_header_pack(&hdr, packed));
    ASSERT_TRUE(memcmp(raw, packed, 16U) == 0);

    /* 正例 2: lc3_24k_mono_10ms_offline_eos */
    parse_hex("424213020211003c0000000c00000078", raw, 16U);
    ASSERT_EQ_INT(BBP_OK, bbp_audio_header_unpack(raw, &hdr));
    ASSERT_TRUE(hdr.end_of_stream && hdr.offline_replay);
    ASSERT_EQ_INT(BBP_CODEC_LC3, hdr.codec);
    ASSERT_EQ_INT(24000U, hdr.sample_rate_hz);
    ASSERT_EQ_INT(1U, hdr.channels);
    ASSERT_EQ_INT(10U, hdr.frame_ms);
    ASSERT_EQ_INT(60U, hdr.payload_len);
    ASSERT_EQ_INT(12U, hdr.seq);
    ASSERT_EQ_INT(120U, hdr.timestamp_ms);
    ASSERT_EQ_INT(BBP_OK, bbp_audio_header_pack(&hdr, packed));
    ASSERT_TRUE(memcmp(raw, packed, 16U) == 0);

    /* 整帧打包与长度失配拒收 */
    memset(payload, 0xAA, sizeof(payload));
    hdr.version = 1U;
    hdr.end_of_stream = false;
    hdr.offline_replay = false;
    hdr.codec = BBP_CODEC_OPUS;
    hdr.sample_rate_hz = 16000U;
    hdr.channels = 1U;
    hdr.frame_ms = 20U;
    hdr.payload_len = 80U;
    ASSERT_EQ_INT(BBP_OK, bbp_audio_frame_pack(&hdr, payload, frame, sizeof(frame), &frame_len));
    ASSERT_EQ_INT(96U, frame_len);
    ASSERT_EQ_INT(BBP_OK, bbp_audio_frame_unpack(frame, frame_len, &hdr, &out_pl));
    ASSERT_TRUE(out_pl == frame + 16U);
    ASSERT_EQ_INT(BBP_ERR_INVALID_FRAME, bbp_audio_frame_unpack(frame, frame_len - 1U, &hdr, &out_pl));

    /* 4 组官方反例 */
    parse_hex("58581001011200500000000000000000", raw, 16U);
    ASSERT_EQ_INT(BBP_ERR_INVALID_MAGIC, bbp_audio_header_unpack(raw, &hdr));

    parse_hex("42421009011200500000000000000000", raw, 16U);
    ASSERT_EQ_INT(BBP_ERR_INVALID_FRAME, bbp_audio_header_unpack(raw, &hdr));

    parse_hex("42421801011200500000000000000000", raw, 16U);
    ASSERT_EQ_INT(BBP_ERR_INVALID_FRAME, bbp_audio_header_unpack(raw, &hdr));

    parse_hex("42421001011240010000000000000000", raw, 16U);
    ASSERT_EQ_INT(BBP_ERR_INVALID_FRAME, bbp_audio_header_unpack(raw, &hdr));
}

static void test_offline_queue_overflow_and_reconnect_safety(void) {
    bbp_offline_queue_t q;
    const bbp_queue_item_t *item = NULL;
    const uint8_t m1[] = "msg-1";
    const uint8_t m2[] = "msg-22";
    const uint8_t m3[] = "msg-333";
    const uint8_t m4[] = "msg-4444";

    /* 容量设为 3，入队 3 条后继续压入第 4、5 条：严禁覆盖旧数据，必须返回 FULL 并递增 overflow_count */
    ASSERT_EQ_INT(BBP_OK, bbp_queue_init(&q, g_slots, 3U));
    ASSERT_EQ_INT(BBP_OK, bbp_queue_enqueue(&q, m1, sizeof(m1) - 1U, 1000ULL, 1U, false));
    ASSERT_EQ_INT(BBP_OK, bbp_queue_enqueue(&q, m2, sizeof(m2) - 1U, 1001ULL, 2U, false));
    ASSERT_EQ_INT(BBP_OK, bbp_queue_enqueue(&q, m3, sizeof(m3) - 1U, 1002ULL, 3U, false));

    ASSERT_EQ_INT(BBP_ERR_QUEUE_FULL, bbp_queue_enqueue(&q, m4, sizeof(m4) - 1U, 1003ULL, 4U, false));
    ASSERT_EQ_INT(1U, q.overflow_count);
    ASSERT_EQ_INT(BBP_ERR_QUEUE_FULL, bbp_queue_enqueue(&q, m4, sizeof(m4) - 1U, 1004ULL, 5U, false));
    ASSERT_EQ_INT(2U, q.overflow_count);
    ASSERT_EQ_INT(3U, q.count);

    /* 未收到 ACK 前，吐出队头并调用 reset_in_flight 模拟断网重连，原队头必须保留 */
    ASSERT_EQ_INT(BBP_OK, bbp_queue_peek_for_send(&q, &item));
    ASSERT_TRUE(q.in_flight);
    ASSERT_EQ_INT(1U, item->seq);
    ASSERT_EQ_INT(BBP_ERR_ALREADY_IN_FLIGHT, bbp_queue_peek_for_send(&q, &item));

    ASSERT_EQ_INT(BBP_OK, bbp_queue_reset_in_flight(&q));
    ASSERT_TRUE(!q.in_flight);
    ASSERT_EQ_INT(3U, q.count);

    /* 按严格 FIFO 确认释放 1 -> 2 -> 3，回收计数与占用字节至 0 */
    ASSERT_EQ_INT(BBP_OK, bbp_queue_peek_for_send(&q, &item));
    ASSERT_EQ_INT(1U, item->seq);
    ASSERT_EQ_INT(BBP_OK, bbp_queue_ack_head(&q));

    ASSERT_EQ_INT(BBP_OK, bbp_queue_peek_for_send(&q, &item));
    ASSERT_EQ_INT(2U, item->seq);
    ASSERT_EQ_INT(BBP_OK, bbp_queue_ack_head(&q));

    ASSERT_EQ_INT(BBP_OK, bbp_queue_peek_for_send(&q, &item));
    ASSERT_EQ_INT(3U, item->seq);
    ASSERT_EQ_INT(BBP_OK, bbp_queue_ack_head(&q));

    ASSERT_EQ_INT(0U, q.count);
    ASSERT_EQ_INT(0U, q.used_bytes);
    ASSERT_TRUE(!q.in_flight);
    ASSERT_EQ_INT(BBP_ERR_QUEUE_EMPTY, bbp_queue_peek_for_send(&q, &item));
}

static void test_client_offline_replay_and_approval_fail_closed(void) {
    const bbp_queue_item_t *item = NULL;
    bbp_audio_header_t ahdr;
    uint8_t frame_buf[BBP_AUDIO_HEADER_SIZE + 8U];
    uint8_t dummy_audio[8] = {1, 2, 3, 4, 5, 6, 7, 8};
    bbp_approval_request_t req;

    ASSERT_EQ_INT(BBP_OK, bbp_client_init(&g_client, g_slots, 4U, "grok-bot"));
    ASSERT_EQ_INT(BBP_OK, bbp_client_set_online(&g_client, false));
    ASSERT_EQ_INT(BBP_STATE_OFFLINE, g_client.state);

    /* 离线排队 turn.start 与音频帧，验证 offline_queued 与 bit1 置位 */
    ASSERT_EQ_INT(BBP_OK,
                  bbp_client_queue_turn_start(&g_client, &g_env_in, g_buf, sizeof(g_buf),
                                              "m-off-1", "t-off-1", BBP_MODALITY_VOICE, 5000ULL));

    memset(&ahdr, 0, sizeof(ahdr));
    ahdr.version = 1U;
    ahdr.end_of_stream = true;
    ahdr.codec = BBP_CODEC_OPUS;
    ahdr.sample_rate_hz = 16000U;
    ahdr.channels = 1U;
    ahdr.frame_ms = 20U;
    ahdr.payload_len = 8U;
    ASSERT_EQ_INT(BBP_OK,
                  bbp_client_queue_audio_frame(&g_client, &ahdr, dummy_audio, frame_buf, sizeof(frame_buf), 5020ULL));

    ASSERT_EQ_INT(BBP_OK, bbp_client_set_online(&g_client, true));
    ASSERT_EQ_INT(BBP_OK, bbp_queue_peek_for_send(&g_client.queue, &item));
    ASSERT_TRUE(!item->is_binary);
    ASSERT_EQ_INT(BBP_OK, bbp_envelope_decode((const char *)item->data, item->len, &g_env_out));
    ASSERT_TRUE(g_env_out.payload.turn_start.offline_queued);
    ASSERT_EQ_INT(BBP_OK, bbp_queue_ack_head(&g_client.queue));

    ASSERT_EQ_INT(BBP_OK, bbp_queue_peek_for_send(&g_client.queue, &item));
    ASSERT_TRUE(item->is_binary);
    ASSERT_EQ_INT(BBP_OK, bbp_audio_frame_unpack(item->data, item->len, &ahdr, NULL));
    ASSERT_TRUE(ahdr.offline_replay && ahdr.end_of_stream);
    ASSERT_EQ_INT(BBP_OK, bbp_queue_ack_head(&g_client.queue));

    /* 审批防重放与超时闭锁测试 */
    memset(&req, 0, sizeof(req));
    copy_str(req.approval_id, sizeof(req.approval_id), "77777777-7777-4777-8777-777777777777");
    copy_str(req.interaction_id, sizeof(req.interaction_id), "88888888-8888-4888-8888-888888888888");
    copy_str(req.nonce_token, sizeof(req.nonce_token), "bb_nonce_once_abcdef0123456789abcdef0123456789");
    req.expires_at_ms = 1796335265000ULL;

    /* 超时决断归约为 deny */
    ASSERT_EQ_INT(BBP_OK,
                  bbp_client_build_approval_decision(&g_client, &req, "d-exp", BBP_DECISION_APPROVE,
                                                     BBP_SOURCE_PHYSICAL_BUTTON, 1796335265001ULL, &g_env_out));
    ASSERT_EQ_INT(BBP_DECISION_DENY, g_env_out.payload.approval_decision.decision);

    /* 未超时首次放行，第二次重放同 nonce_token 强制闭锁 deny */
    ASSERT_EQ_INT(BBP_OK,
                  bbp_client_build_approval_decision(&g_client, &req, "d-ok", BBP_DECISION_APPROVE,
                                                     BBP_SOURCE_PHYSICAL_BUTTON, 1796335264000ULL, &g_env_out));
    ASSERT_EQ_INT(BBP_DECISION_APPROVE, g_env_out.payload.approval_decision.decision);

    ASSERT_EQ_INT(BBP_OK,
                  bbp_client_build_approval_decision(&g_client, &req, "d-rep", BBP_DECISION_APPROVE,
                                                     BBP_SOURCE_PHYSICAL_BUTTON, 1796335264500ULL, &g_env_out));
    ASSERT_EQ_INT(BBP_DECISION_DENY, g_env_out.payload.approval_decision.decision);
}

static void test_null_and_zero_capacity_guards(void) {
    bbp_audio_header_t hdr;
    uint8_t raw[16];
    bbp_offline_queue_t q;
    const bbp_queue_item_t *item = NULL;
    size_t out_len = 0U;

    memset(&hdr, 0, sizeof(hdr));
    memset(&q, 0, sizeof(q));
    memset(raw, 0, sizeof(raw));

    ASSERT_EQ_INT(BBP_ERR_INVALID_ARG, bbp_audio_header_pack(NULL, raw));
    ASSERT_EQ_INT(BBP_ERR_INVALID_ARG, bbp_audio_header_unpack(raw, NULL));
    ASSERT_EQ_INT(BBP_ERR_INVALID_ARG, bbp_audio_frame_pack(&hdr, NULL, raw, 0U, &out_len));
    ASSERT_EQ_INT(BBP_ERR_INVALID_ARG, bbp_audio_frame_unpack(NULL, 16U, &hdr, NULL));

    ASSERT_EQ_INT(BBP_ERR_INVALID_ARG, bbp_envelope_encode(NULL, g_buf, sizeof(g_buf), &out_len));
    ASSERT_EQ_INT(BBP_ERR_INVALID_ARG, bbp_envelope_encode(&g_env_in, g_buf, 0U, &out_len));
    ASSERT_EQ_INT(BBP_ERR_INVALID_ARG, bbp_envelope_decode(NULL, 10U, &g_env_out));
    ASSERT_EQ_INT(BBP_ERR_INVALID_ARG, bbp_envelope_decode("{}", 2U, NULL));

    ASSERT_EQ_INT(BBP_ERR_INVALID_ARG, bbp_queue_init(NULL, g_slots, 2U));
    ASSERT_EQ_INT(BBP_ERR_INVALID_ARG, bbp_queue_init(&q, g_slots, 0U));
    ASSERT_EQ_INT(BBP_ERR_INVALID_ARG, bbp_queue_enqueue(NULL, raw, 4U, 1U, 1U, false));
    ASSERT_EQ_INT(BBP_ERR_INVALID_ARG, bbp_queue_peek_for_send(NULL, &item));
    ASSERT_EQ_INT(BBP_ERR_INVALID_ARG, bbp_queue_ack_head(NULL));
    ASSERT_EQ_INT(BBP_ERR_INVALID_ARG, bbp_queue_reset_in_flight(NULL));
    ASSERT_EQ_INT(BBP_ERR_INVALID_ARG, bbp_client_init(NULL, g_slots, 2U, "grok-bot"));
}

static void fill_utf8_repeat(char *dst, size_t cap, const char *unit, size_t count) {
    size_t ulen = strlen(unit);
    size_t pos = 0U;
    size_t i = 0U;
    for (i = 0U; i < count && pos + ulen < cap; i++) {
        memcpy(dst + pos, unit, ulen);
        pos += ulen;
    }
    dst[pos] = '\0';
}

static void test_json_string_exact_and_writer_null_guards(void) {
    bbp_json_cursor_t cur;
    bbp_json_writer_t w;
    char small_buf[8];
    char tiny_buf[1];
    size_t out_len = 99U;
    bool need_comma = false;

    /* out_cap == 0 或 out_str == NULL 严禁返回 BBP_OK */
    small_buf[0] = (char)0x58;
    ASSERT_EQ_INT(BBP_OK, bbp_json_cursor_init(&cur, "\"hello\"", 7U));
    ASSERT_EQ_INT(BBP_ERR_INVALID_ARG, bbp_json_read_string_exact(&cur, small_buf, 0U, &out_len));
    ASSERT_EQ_INT(0x58, (unsigned char)small_buf[0]);

    ASSERT_EQ_INT(BBP_OK, bbp_json_cursor_init(&cur, "\"hello\"", 7U));
    ASSERT_EQ_INT(BBP_ERR_INVALID_ARG, bbp_json_read_string_exact(&cur, NULL, 10U, &out_len));

    ASSERT_EQ_INT(BBP_OK, bbp_json_cursor_init(&cur, "\"hello\"", 7U));
    ASSERT_EQ_INT(BBP_ERR_INVALID_ARG, bbp_json_read_string(&cur, small_buf, 0U, &out_len));
    ASSERT_EQ_INT(BBP_ERR_INVALID_ARG, bbp_json_read_string(&cur, NULL, 10U, &out_len));

    /* 缓冲不足必须返回 BBP_ERR_BUFFER_TOO_SMALL，而 cap=1 读空串成功 */
    ASSERT_EQ_INT(BBP_OK, bbp_json_cursor_init(&cur, "\"hello\"", 7U));
    ASSERT_EQ_INT(BBP_ERR_BUFFER_TOO_SMALL, bbp_json_read_string_exact(&cur, small_buf, 3U, &out_len));
    ASSERT_EQ_INT(BBP_OK, bbp_json_cursor_init(&cur, "\"a\"", 3U));
    ASSERT_EQ_INT(BBP_ERR_BUFFER_TOO_SMALL, bbp_json_read_string_exact(&cur, tiny_buf, sizeof(tiny_buf), &out_len));
    ASSERT_EQ_INT(BBP_OK, bbp_json_cursor_init(&cur, "\"\"", 2U));
    ASSERT_EQ_INT(BBP_OK, bbp_json_read_string_exact(&cur, tiny_buf, sizeof(tiny_buf), &out_len));
    ASSERT_EQ_INT(0U, out_len);
    ASSERT_EQ_STR("", tiny_buf);

    /* 写入辅助函数防空指针与 NULL 键锁存检查 */
    bbp_json_write_key(NULL, "k", &need_comma);
    bbp_json_write_kv_u64(NULL, "k", 1U, &need_comma);
    bbp_json_write_kv_bool(NULL, "k", true, &need_comma);
    bbp_json_write_kv_str(NULL, "k", "v", &need_comma);
    bbp_json_write_kv_raw(NULL, "k", "{}", &need_comma);
    bbp_json_write_kv_compact_raw(NULL, "k", "{}", &need_comma);

    ASSERT_EQ_INT(BBP_OK, bbp_json_writer_init(&w, small_buf, sizeof(small_buf)));
    bbp_json_write_kv_u64(&w, NULL, 42U, &need_comma);
    ASSERT_EQ_INT(BBP_ERR_INVALID_ARG, w.err);

    ASSERT_EQ_INT(BBP_OK, bbp_json_writer_init(&w, small_buf, sizeof(small_buf)));
    bbp_json_write_kv_bool(&w, NULL, true, &need_comma);
    ASSERT_EQ_INT(BBP_ERR_INVALID_ARG, w.err);
}

static void test_approval_nonce_token_multibyte_alignment(void) {
    bbp_approval_request_t req;
    size_t out_len = 0U;

    /* 45 个汉字（45 码点，135 UTF-8 字节）nonce_token 解码与构造决策全链路 */
    fill_utf8_repeat(g_big_str, sizeof(g_big_str), "\xE6\xB5\x8B", 45U);
    snprintf(g_buf, sizeof(g_buf),
             "{\"version\":\"1.0\",\"type\":\"approval.request\",\"id\":\"ap-cjk-1\","
             "\"ts\":1796335205000,\"seq\":1,\"payload\":{"
             "\"approval_id\":\"77777777-7777-4777-8777-777777777777\","
             "\"interaction_id\":\"88888888-8888-4888-8888-888888888888\","
             "\"nonce_token\":\"%s\","
             "\"bot_id\":\"grok-bot\",\"action\":\"send_msg\","
             "\"title\":\"标题\",\"summary\":\"摘要\","
             "\"risk_level\":\"medium\",\"ttl_seconds\":60,\"expires_at_ms\":1796335265000}}",
             g_big_str);

    ASSERT_EQ_INT(BBP_OK, bbp_envelope_decode(g_buf, strlen(g_buf), &g_env_in));
    req = g_env_in.payload.approval_request;

    ASSERT_EQ_INT(BBP_OK, bbp_client_init(&g_client, g_slots, 4U, "grok-bot"));
    ASSERT_EQ_INT(BBP_OK,
                  bbp_client_build_approval_decision(&g_client, &req, "dec-cjk-1", BBP_DECISION_APPROVE,
                                                     BBP_SOURCE_PHYSICAL_BUTTON, 1796335210000ULL, &g_env_out));
    ASSERT_EQ_INT(BBP_DECISION_APPROVE, g_env_out.payload.approval_decision.decision);
    ASSERT_EQ_STR(g_big_str, g_env_out.payload.approval_decision.nonce_token);
    ASSERT_EQ_INT(BBP_OK, bbp_envelope_encode(&g_env_out, g_buf2, sizeof(g_buf2), &out_len));
    ASSERT_EQ_INT(BBP_OK, bbp_envelope_decode(g_buf2, out_len, &g_env_out));
    ASSERT_EQ_STR(g_big_str, g_env_out.payload.approval_decision.nonce_token);

    /* 128 个 4 字节 Emoji（512 字节）nonce_token 亦须完整支持且防重放生效 */
    fill_utf8_repeat(g_emoji_str, sizeof(g_emoji_str), "\xF0\x9F\x98\x80", 128U);
    snprintf(g_buf, sizeof(g_buf),
             "{\"version\":\"1.0\",\"type\":\"approval.request\",\"id\":\"ap-emoji-1\","
             "\"ts\":1796335205000,\"seq\":2,\"payload\":{"
             "\"approval_id\":\"77777777-7777-4777-8777-777777777777\","
             "\"interaction_id\":\"88888888-8888-4888-8888-888888888888\","
             "\"nonce_token\":\"%s\","
             "\"bot_id\":\"grok-bot\",\"action\":\"send_msg\","
             "\"title\":\"标题\",\"summary\":\"摘要\","
             "\"risk_level\":\"high\",\"ttl_seconds\":60,\"expires_at_ms\":1796335265000}}",
             g_emoji_str);
    ASSERT_EQ_INT(BBP_OK, bbp_envelope_decode(g_buf, strlen(g_buf), &g_env_in));
    req = g_env_in.payload.approval_request;
    ASSERT_EQ_INT(BBP_OK,
                  bbp_client_build_approval_decision(&g_client, &req, "dec-em-1", BBP_DECISION_APPROVE,
                                                     BBP_SOURCE_TOUCH_SCREEN, 1796335210000ULL, &g_env_out));
    ASSERT_EQ_INT(BBP_DECISION_APPROVE, g_env_out.payload.approval_decision.decision);
    ASSERT_EQ_INT(BBP_OK,
                  bbp_client_build_approval_decision(&g_client, &req, "dec-em-2", BBP_DECISION_APPROVE,
                                                     BBP_SOURCE_TOUCH_SCREEN, 1796335211000ULL, &g_env_out));
    ASSERT_EQ_INT(BBP_DECISION_DENY, g_env_out.payload.approval_decision.decision);
}

static void test_four_byte_utf8_emoji_and_error_passthrough(void) {
    size_t out_len = 0U;

    /* 1. display_name 128 个 Emoji (512B) 通过 */
    fill_utf8_repeat(g_emoji_str, sizeof(g_emoji_str), "\xF0\x9F\x98\x80", 128U);
    snprintf(g_buf, sizeof(g_buf),
             "{\"version\":\"1.0\",\"type\":\"device.manifest\",\"id\":\"em-m1\","
             "\"ts\":1,\"seq\":1,\"payload\":{"
             "\"node_id\":\"n1\",\"model_id\":\"m1\",\"display_name\":\"%s\",\"firmware_version\":\"1.0\","
             "\"audio\":{\"codecs\":[\"opus\"],\"sample_rates\":[16000],\"frame_ms\":20},"
             "\"capabilities\":{\"buttons\":true,\"sensors\":true,\"camera\":false,\"offline_queue\":true}}}",
             g_emoji_str);
    ASSERT_EQ_INT(BBP_OK, bbp_envelope_decode(g_buf, strlen(g_buf), &g_env_out));
    ASSERT_EQ_STR(g_emoji_str, g_env_out.payload.device_manifest.display_name);

    /* 2. ui.card title(128 Emoji=512B) 与 body(2048 Emoji=8192B) 通过 */
    fill_utf8_repeat(g_big_str, sizeof(g_big_str), "\xF0\x9F\x98\x80", 2048U);
    snprintf(g_buf, sizeof(g_buf),
             "{\"version\":\"1.0\",\"type\":\"ui.card\",\"id\":\"em-c1\","
             "\"ts\":1,\"seq\":2,\"payload\":{"
             "\"card_id\":\"c1\",\"title\":\"%.512s\",\"body\":\"%.8192s\","
             "\"urgency\":\"normal\",\"ttl_seconds\":30}}",
             g_emoji_str, g_big_str);
    ASSERT_EQ_INT(BBP_OK, bbp_envelope_decode(g_buf, strlen(g_buf), &g_env_out));
    ASSERT_EQ_INT(BBP_OK, bbp_envelope_encode(&g_env_out, g_buf2, sizeof(g_buf2), &out_len));
    ASSERT_EQ_INT(BBP_OK, bbp_envelope_decode(g_buf2, out_len, &g_env_in));
    ASSERT_EQ_STR(g_big_str, g_env_in.payload.ui_card.body);

    /* 3. approval.request action(128 Emoji), title(96 Emoji), summary(512 Emoji) 通过 */
    fill_utf8_repeat(g_big_str, sizeof(g_big_str), "\xF0\x9F\x98\x80", 96U);
    fill_utf8_repeat(g_buf2, sizeof(g_buf2), "\xF0\x9F\x98\x80", 512U);
    snprintf(g_buf, sizeof(g_buf),
             "{\"version\":\"1.0\",\"type\":\"approval.request\",\"id\":\"em-a1\","
             "\"ts\":1,\"seq\":3,\"payload\":{"
             "\"approval_id\":\"77777777-7777-4777-8777-777777777777\","
             "\"interaction_id\":\"88888888-8888-4888-8888-888888888888\","
             "\"nonce_token\":\"bb_nonce_once_abcdef0123456789abcdef0123456789\","
             "\"bot_id\":\"grok-bot\",\"action\":\"%.512s\",\"title\":\"%.384s\",\"summary\":\"%.2048s\","
             "\"risk_level\":\"low\",\"ttl_seconds\":60,\"expires_at_ms\":99999}}",
             g_emoji_str, g_big_str, g_buf2);
    ASSERT_EQ_INT(BBP_OK, bbp_envelope_decode(g_buf, strlen(g_buf), &g_env_out));

    /* 4. turn.done.final_text 与 turn.text 16384 个 Emoji (65536B) 全兼容 */
    fill_utf8_repeat(g_big_str, sizeof(g_big_str), "\xF0\x9F\x98\x80", 1024U);
    snprintf(g_buf, sizeof(g_buf),
             "{\"version\":\"1.0\",\"type\":\"turn.done\",\"id\":\"em-td1\","
             "\"ts\":1,\"seq\":4,\"payload\":{\"turn_id\":\"t1\",\"final_text\":\"%s\",\"finish_reason\":\"completed\"}}",
             g_big_str);
    ASSERT_EQ_INT(BBP_OK, bbp_envelope_decode(g_buf, strlen(g_buf), &g_env_out));
    ASSERT_EQ_STR(g_big_str, g_env_out.payload.turn_done.final_text);

    fill_utf8_repeat(g_big_str, sizeof(g_big_str), "\xF0\x9F\x98\x80", 16384U);
    snprintf(g_buf, sizeof(g_buf),
             "{\"version\":\"1.0\",\"type\":\"turn.text\",\"id\":\"em-tt1\","
             "\"ts\":1,\"seq\":4,\"payload\":{\"turn_id\":\"t1\",\"text\":\"%s\",\"role\":\"user\"}}",
             g_big_str);
    ASSERT_EQ_INT(BBP_OK, bbp_envelope_decode(g_buf, strlen(g_buf), &g_env_out));
    ASSERT_EQ_INT(BBP_OK, bbp_envelope_encode(&g_env_out, g_buf2, sizeof(g_buf2), &out_len));
    ASSERT_EQ_INT(BBP_OK, bbp_envelope_decode(g_buf2, out_len, &g_env_in));
    ASSERT_EQ_STR(g_big_str, g_env_in.payload.turn_text.text);

    /* 5. 定长缓冲溢出必须原样透传 BBP_ERR_BUFFER_TOO_SMALL (-2)，绝不掩盖成 -4 */
    fill_utf8_repeat(g_big_str, sizeof(g_big_str), "a", BBP_TURN_DELTA_BUF_SIZE + 10U);
    snprintf(g_buf, sizeof(g_buf),
             "{\"version\":\"1.0\",\"type\":\"turn.delta\",\"id\":\"td-over\","
             "\"ts\":1,\"seq\":4,\"payload\":{\"turn_id\":\"t1\",\"text_delta\":\"%s\",\"final_chunk\":false}}",
             g_big_str);
    ASSERT_EQ_INT(BBP_ERR_BUFFER_TOO_SMALL, bbp_envelope_decode(g_buf, strlen(g_buf), &g_env_out));

    /* 6. 超长未知键名（200 字节）仍正常跳过，且内含孤立代理项时仍报 -3 */
    fill_utf8_repeat(g_big_str, sizeof(g_big_str), "k", 200U);
    snprintf(g_buf, sizeof(g_buf),
             "{\"version\":\"1.0\",\"type\":\"turn.cancel\",\"id\":\"uk-1\","
             "\"ts\":1,\"seq\":5,\"%s\":\"ignored\",\"payload\":{\"turn_id\":\"t1\",\"reason\":\"abort\"}}",
             g_big_str);
    ASSERT_EQ_INT(BBP_OK, bbp_envelope_decode(g_buf, strlen(g_buf), &g_env_out));

    snprintf(g_buf, sizeof(g_buf),
             "{\"version\":\"1.0\",\"type\":\"turn.cancel\",\"id\":\"uk-2\","
             "\"ts\":1,\"seq\":6,\"%s\\uD800\":\"bad\",\"payload\":{\"turn_id\":\"t1\",\"reason\":\"abort\"}}",
             g_big_str);
    ASSERT_EQ_INT(BBP_ERR_INVALID_JSON, bbp_envelope_decode(g_buf, strlen(g_buf), &g_env_out));
}

static void test_client_init_bot_id_validation(void) {
    ASSERT_EQ_INT(BBP_ERR_SCHEMA_MISMATCH, bbp_client_init(&g_client, g_slots, 4U, "ab"));
    ASSERT_EQ_INT(BBP_ERR_SCHEMA_MISMATCH, bbp_client_init(&g_client, g_slots, 4U, ""));
    ASSERT_EQ_INT(BBP_ERR_SCHEMA_MISMATCH, bbp_client_init(&g_client, g_slots, 4U, "-abc"));
    ASSERT_EQ_INT(BBP_ERR_SCHEMA_MISMATCH, bbp_client_init(&g_client, g_slots, 4U, "abc-"));
    ASSERT_EQ_INT(BBP_ERR_SCHEMA_MISMATCH, bbp_client_init(&g_client, g_slots, 4U, "Bot1"));

    ASSERT_EQ_INT(BBP_OK, bbp_client_init(&g_client, g_slots, 4U, "grok-bot"));
    /* 非法 msg_id 失败时不得消耗 next_seq */
    ASSERT_EQ_INT(BBP_ERR_SCHEMA_MISMATCH,
                  bbp_client_queue_turn_start(&g_client, &g_env_in, g_buf, sizeof(g_buf),
                                              "bad.id", "turn-1", BBP_MODALITY_TEXT, 1000ULL));
    ASSERT_EQ_INT(0ULL, g_client.next_seq);
}

static void test_duplicate_keys_single_line_and_depth_symmetry(void) {
    size_t out_len = 0U;
    size_t i = 0U;
    size_t pos = 0U;
    int err = 0;

    /* 1. 重复键拒绝：顶层重复 version 与 device.result 互斥重复状态 */
    {
        const char *dup_ver =
            "{\"version\":\"2.0\",\"version\":\"1.0\",\"type\":\"turn.cancel\",\"id\":\"c1\","
            "\"ts\":1,\"seq\":1,\"payload\":{\"turn_id\":\"t1\",\"reason\":\"abort\"}}";
        const char *dup_res =
            "{\"version\":\"1.0\",\"type\":\"device.result\",\"id\":\"r1\",\"ts\":1,\"seq\":1,"
            "\"payload\":{\"invoke_id\":\"inv1\",\"ok\":true,\"payload\":{\"a\":1},"
            "\"ok\":false,\"error\":{\"code\":\"E1\",\"message\":\"err\"}}}";
        const char *dup_guide =
            "{\"version\":\"1.0\",\"type\":\"device.manifest\",\"id\":\"m1\",\"ts\":1,\"seq\":1,\"payload\":{"
            "\"node_id\":\"n1\",\"model_id\":\"m1\",\"display_name\":\"d1\",\"firmware_version\":\"1.0\","
            "\"audio\":{\"codecs\":[\"opus\"],\"sample_rates\":[16000],\"frame_ms\":20},"
            "\"capabilities\":{\"buttons\":true,\"sensors\":true,\"camera\":false,\"offline_queue\":true},"
            "\"guide\":\"a\",\"guide\":\"b\"}}";
        ASSERT_EQ_INT(BBP_ERR_INVALID_JSON, bbp_envelope_decode(dup_ver, strlen(dup_ver), &g_env_out));
        ASSERT_EQ_INT(BBP_ERR_INVALID_JSON, bbp_envelope_decode(dup_res, strlen(dup_res), &g_env_out));
        ASSERT_EQ_INT(BBP_ERR_INVALID_JSON, bbp_envelope_decode(dup_guide, strlen(dup_guide), &g_env_out));
    }

    /* 2. 多行 params 压缩为单行输出（保留字符串内部转义 \n） */
    {
        const char *multiline_invoke =
            "{\"version\":\"1.0\",\"type\":\"device.invoke\",\"id\":\"inv-ml\",\"ts\":1,\"seq\":1,"
            "\"payload\":{\"invoke_id\":\"i1\",\"command\":\"device.say\","
            "\"params\":{\n  \"text\": \"line1\\nline2\",\r\n  \"n\": 1\n},\"timeout_ms\":1000}}";
        ASSERT_EQ_INT(BBP_OK, bbp_envelope_decode(multiline_invoke, strlen(multiline_invoke), &g_env_out));
        ASSERT_EQ_INT(BBP_OK, bbp_envelope_encode(&g_env_out, g_buf, sizeof(g_buf), &out_len));
        ASSERT_TRUE(strchr(g_buf, '\n') == NULL);
        ASSERT_TRUE(strchr(g_buf, '\r') == NULL);
        ASSERT_EQ_INT(BBP_OK, bbp_envelope_decode(g_buf, out_len, &g_env_in));
    }

    /* 3. 编解码深度对称性：params 含 14 层对象（信封共 16 层）编解码均成功；15 层（共 17 层）编解码同步拒收 */
    bbp_envelope_init(&g_env_in, BBP_MSG_DEVICE_INVOKE);
    copy_str(g_env_in.id, sizeof(g_env_in.id), "depth-14");
    copy_str(g_env_in.payload.device_invoke.invoke_id, sizeof(g_env_in.payload.device_invoke.invoke_id), "inv-d14");
    copy_str(g_env_in.payload.device_invoke.command, sizeof(g_env_in.payload.device_invoke.command), "device.ping");
    g_env_in.payload.device_invoke.timeout_ms = 1000U;

    pos = 0U;
    for (i = 0U; i < 14U; i++) {
        if (i > 0U) {
            memcpy(g_env_in.payload.device_invoke.params_json + pos, "\"a\":", 4U);
            pos += 4U;
        }
        g_env_in.payload.device_invoke.params_json[pos++] = '{';
    }
    for (i = 0U; i < 14U; i++) {
        g_env_in.payload.device_invoke.params_json[pos++] = '}';
    }
    g_env_in.payload.device_invoke.params_json[pos] = '\0';
    ASSERT_EQ_INT(BBP_OK, bbp_envelope_encode(&g_env_in, g_buf, sizeof(g_buf), &out_len));
    ASSERT_EQ_INT(BBP_OK, bbp_envelope_decode(g_buf, out_len, &g_env_out));

    pos = 0U;
    for (i = 0U; i < 15U; i++) {
        if (i > 0U) {
            memcpy(g_env_in.payload.device_invoke.params_json + pos, "\"a\":", 4U);
            pos += 4U;
        }
        g_env_in.payload.device_invoke.params_json[pos++] = '{';
    }
    for (i = 0U; i < 15U; i++) {
        g_env_in.payload.device_invoke.params_json[pos++] = '}';
    }
    g_env_in.payload.device_invoke.params_json[pos] = '\0';
    err = bbp_envelope_encode(&g_env_in, g_buf, sizeof(g_buf), &out_len);
    ASSERT_EQ_INT(BBP_ERR_INVALID_JSON, err);
}

static void test_enum_to_str_defensive_safety(void) {
    size_t out_len = 0U;

    /* 未知枚举必须永不返回 NULL，且校验路径严格拒收绝不输出 "unknown" */
    ASSERT_TRUE(bbp_terminal_state_to_str((bbp_terminal_state_t)99) != NULL);
    ASSERT_EQ_STR("unknown", bbp_terminal_state_to_str((bbp_terminal_state_t)99));
    ASSERT_TRUE(!bbp_terminal_state_is_valid((bbp_terminal_state_t)99));

    ASSERT_TRUE(bbp_audio_codec_to_str((bbp_audio_codec_t)99) != NULL);
    ASSERT_EQ_STR("unknown", bbp_audio_codec_to_str((bbp_audio_codec_t)99));
    ASSERT_TRUE(!bbp_audio_codec_is_valid((bbp_audio_codec_t)99));

    ASSERT_TRUE(bbp_msg_type_to_str((bbp_msg_type_t)99) != NULL);
    ASSERT_EQ_STR("unknown", bbp_msg_type_to_str((bbp_msg_type_t)99));
    ASSERT_TRUE(!bbp_msg_type_is_valid((bbp_msg_type_t)99));

    bbp_envelope_init(&g_env_in, BBP_MSG_TURN_ACK);
    copy_str(g_env_in.id, sizeof(g_env_in.id), "bad-enum");
    copy_str(g_env_in.payload.turn_ack.turn_id, sizeof(g_env_in.payload.turn_ack.turn_id), "t1");
    copy_str(g_env_in.payload.turn_ack.task_id, sizeof(g_env_in.payload.turn_ack.task_id), "task-1");
    copy_str(g_env_in.payload.turn_ack.bot_id, sizeof(g_env_in.payload.turn_ack.bot_id), "grok-bot");
    g_env_in.payload.turn_ack.state = (bbp_terminal_state_t)99;
    ASSERT_EQ_INT(BBP_ERR_SCHEMA_MISMATCH, bbp_envelope_encode(&g_env_in, g_buf, sizeof(g_buf), &out_len));

    bbp_envelope_init(&g_env_in, (bbp_msg_type_t)99);
    copy_str(g_env_in.id, sizeof(g_env_in.id), "bad-type");
    ASSERT_EQ_INT(BBP_ERR_SCHEMA_MISMATCH, bbp_envelope_encode(&g_env_in, g_buf, sizeof(g_buf), &out_len));
}

int main(void) {
    RUN_TEST(test_all_16_primitives_roundtrip);
    RUN_TEST(test_reordered_keys_and_unknown_extensions);
    RUN_TEST(test_utf8_byte_limit_cjk_oversize);
    RUN_TEST(test_json_adversarial_and_recovery);
    RUN_TEST(test_audio_header_and_frame_vectors);
    RUN_TEST(test_offline_queue_overflow_and_reconnect_safety);
    RUN_TEST(test_client_offline_replay_and_approval_fail_closed);
    RUN_TEST(test_null_and_zero_capacity_guards);
    RUN_TEST(test_json_string_exact_and_writer_null_guards);
    RUN_TEST(test_approval_nonce_token_multibyte_alignment);
    RUN_TEST(test_four_byte_utf8_emoji_and_error_passthrough);
    RUN_TEST(test_client_init_bot_id_validation);
    RUN_TEST(test_duplicate_keys_single_line_and_depth_symmetry);
    RUN_TEST(test_enum_to_str_defensive_safety);

    printf("总计运行 %d 项测试，失败 %d 项。\n", g_tests_run, g_tests_failed);
    return (g_tests_failed == 0) ? 0 : 1;
}
