"""特性 F31 与 F32 端到端黑盒测试套件（BBP-Lite 4G C99 轻终端核与户外 BLE 伴侣中继核）。

覆盖 TEST_INFRA.md 第 5/6 章：
- F31 第 1 层（TC-F31-L1-01 .. TC-F31-L1-05）与第 2 层（TC-F31-L2-01 .. TC-F31-L2-05）；
- F32 第 1 层（TC-F32-L1-01 .. TC-F32-L1-05）与第 2 层（TC-F32-L2-01 .. TC-F32-L2-05）。
严禁导入 botbod_hub / adapters.*，严禁在源码中出现 R1–R5 禁忌明文。
"""

from __future__ import annotations

import asyncio
import importlib
import json
import sys
from pathlib import Path
from typing import Any

import jsonschema
import pytest

from tests.e2e.drivers.c99_runner import C99Runner
from tests.e2e.drivers.cli_and_web_driver import InMemoryGattPipe

_COMPANION_SRC = Path(__file__).resolve().parents[3] / "companion" / "src"


def _companion() -> Any:
    """将 companion/src 挂载到路径后导入户外 BLE 伴侣中继公开模块。"""
    src_str = str(_COMPANION_SRC)
    if src_str not in sys.path:
        sys.path.insert(0, src_str)
    return importlib.import_module("botbod_companion")

_C99_TEST_HARNESS = r"""
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "bbp_lite/bbp_lite.h"

static int test_codec_roundtrip(void) {
    bbp_envelope_t *env = (bbp_envelope_t *)calloc(1, sizeof(bbp_envelope_t));
    bbp_envelope_t *dec = (bbp_envelope_t *)calloc(1, sizeof(bbp_envelope_t));
    char *json_buf = (char *)malloc(8192);
    if (!env || !dec || !json_buf) {
        free(env); free(dec); free(json_buf);
        return 10;
    }

    size_t out_len = 0U;

    /* 1. device.manifest */
    bbp_envelope_init(env, BBP_MSG_DEVICE_MANIFEST);
    snprintf(env->id, sizeof(env->id), "msg-m-1");
    env->ts = 1733200000001ULL;
    env->seq = 1ULL;
    snprintf(env->payload.device_manifest.node_id, sizeof(env->payload.device_manifest.node_id),
             "cat1-4g-node-01");
    snprintf(env->payload.device_manifest.model_id, sizeof(env->payload.device_manifest.model_id),
             "ec800m-devkit");
    snprintf(env->payload.device_manifest.display_name,
             sizeof(env->payload.device_manifest.display_name), "Cat.1 4G Terminal");
    snprintf(env->payload.device_manifest.firmware_version,
             sizeof(env->payload.device_manifest.firmware_version), "0.1.0");
    env->payload.device_manifest.audio.codecs[0] = BBP_CODEC_OPUS;
    env->payload.device_manifest.audio.codec_count = 1U;
    env->payload.device_manifest.audio.sample_rates[0] = 16000U;
    env->payload.device_manifest.audio.sample_rate_count = 1U;
    env->payload.device_manifest.audio.frame_ms = 20U;
    env->payload.device_manifest.capabilities.buttons = true;
    env->payload.device_manifest.capabilities.offline_queue = true;

    if (bbp_envelope_encode(env, json_buf, 8192U, &out_len) != BBP_OK) return 11;
    printf("%s\n", json_buf);
    if (bbp_envelope_decode(json_buf, out_len, dec) != BBP_OK) return 12;
    if (dec->type != BBP_MSG_DEVICE_MANIFEST ||
        strcmp(dec->payload.device_manifest.node_id, "cat1-4g-node-01") != 0) return 13;

    /* 2. turn.start */
    bbp_envelope_init(env, BBP_MSG_TURN_START);
    snprintf(env->id, sizeof(env->id), "msg-ts-2");
    env->ts = 1733200000002ULL;
    env->seq = 2ULL;
    snprintf(env->payload.turn_start.turn_id, sizeof(env->payload.turn_start.turn_id), "turn-4g-1");
    env->payload.turn_start.modality = BBP_MODALITY_TEXT;
    env->payload.turn_start.has_offline_queued = true;
    env->payload.turn_start.offline_queued = true;
    if (bbp_envelope_encode(env, json_buf, 8192U, &out_len) != BBP_OK) return 14;
    printf("%s\n", json_buf);
    if (bbp_envelope_decode(json_buf, out_len, dec) != BBP_OK) return 15;
    if (!dec->payload.turn_start.offline_queued) return 16;

    /* 3. turn.end */
    bbp_envelope_init(env, BBP_MSG_TURN_END);
    snprintf(env->id, sizeof(env->id), "msg-te-3");
    env->ts = 1733200000003ULL;
    env->seq = 3ULL;
    snprintf(env->payload.turn_end.turn_id, sizeof(env->payload.turn_end.turn_id), "turn-4g-1");
    env->payload.turn_end.reason = BBP_TURN_END_BUTTON_RELEASED;
    env->payload.turn_end.total_audio_frames = 5ULL;
    if (bbp_envelope_encode(env, json_buf, 8192U, &out_len) != BBP_OK) return 17;
    printf("%s\n", json_buf);
    if (bbp_envelope_decode(json_buf, out_len, dec) != BBP_OK) return 18;
    if (dec->payload.turn_end.total_audio_frames != 5ULL) return 19;

    /* 4. bot.switch */
    bbp_envelope_init(env, BBP_MSG_BOT_SWITCH);
    snprintf(env->id, sizeof(env->id), "msg-bs-4");
    env->ts = 1733200000004ULL;
    env->seq = 4ULL;
    env->payload.bot_switch.direction = BBP_SWITCH_REQUEST;
    env->payload.bot_switch.has_target_bot_id = true;
    snprintf(env->payload.bot_switch.target_bot_id,
             sizeof(env->payload.bot_switch.target_bot_id), "grok-bot");
    if (bbp_envelope_encode(env, json_buf, 8192U, &out_len) != BBP_OK) return 20;
    printf("%s\n", json_buf);
    if (bbp_envelope_decode(json_buf, out_len, dec) != BBP_OK) return 21;
    if (strcmp(dec->payload.bot_switch.target_bot_id, "grok-bot") != 0) return 22;

    /* 5. approval.decision */
    bbp_envelope_init(env, BBP_MSG_APPROVAL_DECISION);
    snprintf(env->id, sizeof(env->id), "msg-ad-5");
    env->ts = 1733200000005ULL;
    env->seq = 5ULL;
    snprintf(env->payload.approval_decision.approval_id,
             sizeof(env->payload.approval_decision.approval_id),
             "11111111-1111-4111-8111-111111111111");
    snprintf(env->payload.approval_decision.interaction_id,
             sizeof(env->payload.approval_decision.interaction_id),
             "22222222-2222-4222-8222-222222222222");
    snprintf(env->payload.approval_decision.nonce_token,
             sizeof(env->payload.approval_decision.nonce_token),
             "nonce_4g_test_0123456789abcdef01234567");
    env->payload.approval_decision.decision = BBP_DECISION_DENY;
    env->payload.approval_decision.source = BBP_SOURCE_PHYSICAL_BUTTON;
    env->payload.approval_decision.decided_at_ms = 1733200000050ULL;
    if (bbp_envelope_encode(env, json_buf, 8192U, &out_len) != BBP_OK) return 23;
    printf("%s\n", json_buf);
    if (bbp_envelope_decode(json_buf, out_len, dec) != BBP_OK) return 24;
    if (dec->payload.approval_decision.decision != BBP_DECISION_DENY) return 25;

    free(env);
    free(dec);
    free(json_buf);
    return 0;
}

static int test_queue_fifo_and_ack(void) {
    bbp_queue_item_t *slots = (bbp_queue_item_t *)calloc(3U, sizeof(bbp_queue_item_t));
    bbp_offline_queue_t q;
    if (!slots) return 30;
    if (bbp_queue_init(&q, slots, 3U) != BBP_OK) { free(slots); return 31; }

    const char *m1 = "{\"n\":1}";
    const char *m2 = "{\"n\":22}";
    const char *m3 = "{\"n\":333}";
    if (bbp_queue_enqueue(&q, (const uint8_t *)m1, strlen(m1), 100ULL, 1U, false) != BBP_OK) {
        return 32;
    }
    if (bbp_queue_enqueue(&q, (const uint8_t *)m2, strlen(m2), 200ULL, 2U, false) != BBP_OK) {
        return 33;
    }
    if (bbp_queue_enqueue(&q, (const uint8_t *)m3, strlen(m3), 300ULL, 3U, false) != BBP_OK) {
        return 34;
    }

    const bbp_queue_item_t *item = NULL;
    for (uint32_t expected_seq = 1U; expected_seq <= 3U; ++expected_seq) {
        if (bbp_queue_peek_for_send(&q, &item) != BBP_OK) return 35;
        if (item->seq != expected_seq) return 36;
        if (bbp_queue_ack_head(&q) != BBP_OK) return 37;
    }
    if (q.count != 0U || q.used_bytes != 0U || q.in_flight) return 38;
    free(slots);
    return 0;
}

static int test_downlink_decode(void) {
    bbp_envelope_t *dec = (bbp_envelope_t *)calloc(1, sizeof(bbp_envelope_t));
    if (!dec) return 40;

    const char *card_json =
        "{\"version\":\"1.0\",\"type\":\"ui.card\",\"id\":\"c-1\",\"ts\":1733200001000,\"seq\":1,"
        "\"payload\":{\"card_id\":\"card_01\",\"title\":\"通知\",\"body\":\"邮件已发送\","
        "\"urgency\":\"normal\",\"ttl_seconds\":30}}";
    if (bbp_envelope_decode(card_json, strlen(card_json), dec) != BBP_OK) return 41;
    if (dec->type != BBP_MSG_UI_CARD ||
        strcmp(dec->payload.ui_card.card_id, "card_01") != 0) return 42;

    const char *app_json =
        "{\"version\":\"1.0\",\"type\":\"approval.request\",\"id\":\"a-1\",\"ts\":1733200002000,\"seq\":2,"
        "\"payload\":{\"approval_id\":\"aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa\","
        "\"interaction_id\":\"bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb\","
        "\"nonce_token\":\"nonce_downlink_0123456789abcdef0123456789\","
        "\"bot_id\":\"grok-bot\",\"action\":\"send_mail\",\"title\":\"确认发送\","
        "\"summary\":\"向团队发送周报\",\"risk_level\":\"high\",\"ttl_seconds\":30,"
        "\"expires_at_ms\":1733200032000,\"options\":[\"确认\",\"拒绝\"]}}";
    if (bbp_envelope_decode(app_json, strlen(app_json), dec) != BBP_OK) return 43;
    if (dec->type != BBP_MSG_APPROVAL_REQUEST ||
        strcmp(dec->payload.approval_request.approval_id,
               "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa") != 0 ||
        dec->payload.approval_request.option_count != 2U ||
        strcmp(dec->payload.approval_request.options[1], "拒绝") != 0) return 44;

    free(dec);
    return 0;
}

static int test_queue_full_policy(void) {
    bbp_queue_item_t *slots = (bbp_queue_item_t *)calloc(2U, sizeof(bbp_queue_item_t));
    bbp_offline_queue_t q;
    if (!slots) return 50;
    bbp_queue_init(&q, slots, 2U);

    if (bbp_queue_enqueue(&q, (const uint8_t *)"A", 1U, 1ULL, 1U, false) != BBP_OK) return 51;
    if (bbp_queue_enqueue(&q, (const uint8_t *)"B", 1U, 2ULL, 2U, false) != BBP_OK) return 52;

    bbp_err_t err = bbp_queue_enqueue(&q, (const uint8_t *)"C", 1U, 3ULL, 3U, false);
    if (err != BBP_ERR_QUEUE_FULL || q.overflow_count != 1U || q.count != 2U) return 53;

    const bbp_queue_item_t *item = NULL;
    if (bbp_queue_peek_for_send(&q, &item) != BBP_OK || item->seq != 1U || item->data[0] != 'A') {
        return 54;
    }
    free(slots);
    return 0;
}

static int test_truncated_and_empty_json(void) {
    bbp_envelope_t *dec = (bbp_envelope_t *)calloc(1, sizeof(bbp_envelope_t));
    if (!dec) return 60;

    if (bbp_envelope_decode("{\"version\":\"1.0\",\"type\":", 24U, dec) >= 0) return 61;
    if (bbp_envelope_decode("", 0U, dec) >= 0) return 62;

    const char *valid =
        "{\"version\":\"1.0\",\"type\":\"turn.text\",\"id\":\"t-1\",\"ts\":100,\"seq\":1,"
        "\"payload\":{\"turn_id\":\"turn-1\",\"text\":\"恢复正常\",\"role\":\"user\"}}";
    if (bbp_envelope_decode(valid, strlen(valid), dec) != BBP_OK) return 63;

    free(dec);
    return 0;
}

static int test_unacked_disconnect_preserve(void) {
    bbp_queue_item_t *slots = (bbp_queue_item_t *)calloc(2U, sizeof(bbp_queue_item_t));
    bbp_client_ctx_t *ctx = (bbp_client_ctx_t *)calloc(1, sizeof(bbp_client_ctx_t));
    if (!slots || !ctx) { free(slots); free(ctx); return 70; }

    if (bbp_client_init(ctx, slots, 2U, "grok-bot") != BBP_OK) return 71;
    bbp_client_set_online(ctx, false);
    if (bbp_queue_enqueue(
            &ctx->queue, (const uint8_t *)"FIRST", 5U, 100ULL, 10U, false) != BBP_OK) {
        return 72;
    }

    bbp_client_set_online(ctx, true);
    const bbp_queue_item_t *item = NULL;
    if (bbp_queue_peek_for_send(&ctx->queue, &item) != BBP_OK || item->seq != 10U) return 73;

    /* 模拟未收到 ACK 即再次掉网后重连 */
    bbp_client_set_online(ctx, false);
    bbp_client_set_online(ctx, true);
    if (ctx->queue.count != 1U || ctx->queue.in_flight) return 74;

    item = NULL;
    if (bbp_queue_peek_for_send(&ctx->queue, &item) != BBP_OK || item->seq != 10U) return 75;
    if (bbp_queue_ack_head(&ctx->queue) != BBP_OK || ctx->queue.count != 0U) return 76;

    free(ctx);
    free(slots);
    return 0;
}

static int test_null_and_zero_cap(void) {
    bbp_envelope_t *env = (bbp_envelope_t *)calloc(1, sizeof(bbp_envelope_t));
    char small[4];
    size_t out_len = 99U;
    if (!env) return 80;

    bbp_envelope_init(env, BBP_MSG_TURN_CANCEL);
    snprintf(env->id, sizeof(env->id), "c-1");
    env->ts = 100ULL;
    env->seq = 1ULL;
    snprintf(env->payload.turn_cancel.turn_id, sizeof(env->payload.turn_cancel.turn_id), "turn-x");

    if (bbp_envelope_encode(NULL, small, sizeof(small), &out_len) != BBP_ERR_INVALID_ARG) return 81;
    if (bbp_envelope_encode(env, NULL, 10U, &out_len) != BBP_ERR_INVALID_ARG) return 82;
    if (bbp_envelope_encode(env, small, 0U, &out_len) != BBP_ERR_INVALID_ARG) return 83;
    if (bbp_envelope_encode(env, small, sizeof(small), &out_len) != BBP_ERR_BUFFER_TOO_SMALL) {
        return 84;
    }
    if (bbp_queue_init(NULL, NULL, 0U) != BBP_ERR_INVALID_ARG) return 85;
    if (bbp_audio_header_pack(NULL, NULL) != BBP_ERR_INVALID_ARG) return 86;

    free(env);
    return 0;
}

int main(int argc, char **argv) {
    const char *mode = (argc > 1) ? argv[1] : "all";
    if (strcmp(mode, "codec_roundtrip") == 0) return test_codec_roundtrip();
    if (strcmp(mode, "queue_fifo") == 0) return test_queue_fifo_and_ack();
    if (strcmp(mode, "downlink_decode") == 0) return test_downlink_decode();
    if (strcmp(mode, "queue_full") == 0) return test_queue_full_policy();
    if (strcmp(mode, "truncated_json") == 0) return test_truncated_and_empty_json();
    if (strcmp(mode, "unacked_preserve") == 0) return test_unacked_disconnect_preserve();
    if (strcmp(mode, "null_and_zero") == 0) return test_null_and_zero_cap();

    int rc = 0;
    if ((rc = test_codec_roundtrip()) != 0) return rc;
    if ((rc = test_queue_fifo_and_ack()) != 0) return rc;
    if ((rc = test_downlink_decode()) != 0) return rc;
    if ((rc = test_queue_full_policy()) != 0) return rc;
    if ((rc = test_truncated_and_empty_json()) != 0) return rc;
    if ((rc = test_unacked_disconnect_preserve()) != 0) return rc;
    if ((rc = test_null_and_zero_cap()) != 0) return rc;
    printf("all_c99_passed\n");
    return 0;
}
"""


def _compile_c99_4g_binary(repo_root: Path, c99_runner: C99Runner, build_dir: Path) -> Path:
    """使用 -std=c99 -Wall -Wextra -Werror 与 ASan/UBSan 编译 4G 轻终端核与测试驱动。"""
    src_dir = repo_root / "firmware" / "bbp-lite-4g" / "src"
    inc_dir = repo_root / "firmware" / "bbp-lite-4g" / "include"
    c_sources = [p for p in sorted(src_dir.glob("*.c")) if p.name != "bbp_cli.c"]
    assert len(c_sources) >= 4

    harness = build_dir / "bbp_4g_harness.c"
    harness.write_text(_C99_TEST_HARNESS, encoding="utf-8")

    bin_path = build_dir / "bbp_4g_test_bin"
    c99_runner.compile(
        [*c_sources, harness],
        bin_path,
        include_dirs=[inc_dir],
        sanitizers=True,
        strict_warnings=True,
    )
    return bin_path


# ==============================================================================
# F31：BBP-Lite 4G 轻终端核（第 1 层 5 条 + 第 2 层 5 条）
# ==============================================================================


@pytest.mark.tier1
@pytest.mark.firmware_web
def test_f31_l1_01_c99_strict_compile_zero_warnings(
    repo_root: Path, c99_runner: C99Runner, tmp_path: Path
) -> None:
    """TC-F31-L1-01：以 -std=c99 -Wall -Wextra -Werror 编译 4G 轻终端核零警告零错误。"""
    bin_path = _compile_c99_4g_binary(repo_root, c99_runner, tmp_path)
    res = c99_runner.run(bin_path, args=["all"])
    assert res.returncode == 0, res.stderr
    assert "all_c99_passed" in res.stdout


@pytest.mark.tier1
@pytest.mark.firmware_web
def test_f31_l1_02_core_primitives_c99_roundtrip_and_schema(
    repo_root: Path, c99_runner: C99Runner, tmp_path: Path
) -> None:
    """TC-F31-L1-02：C99 编解码五大核心原语无损还原，且输出 JSON 通过契约 Schema 校验。"""
    bin_path = _compile_c99_4g_binary(repo_root, c99_runner, tmp_path)
    res = c99_runner.run(bin_path, args=["codec_roundtrip"])
    assert res.returncode == 0, res.stderr

    schema = json.loads(
        (repo_root / "spec" / "bbp-lite" / "v1" / "envelope.schema.json").read_text(
            encoding="utf-8"
        )
    )
    validator = jsonschema.Draft202012Validator(schema)

    lines = [line.strip() for line in res.stdout.splitlines() if line.strip()]
    assert len(lines) == 5
    for line in lines:
        obj = json.loads(line)
        errs = list(validator.iter_errors(obj))
        assert not errs, f"C99 编码报文未通过契约校验: {errs}"


@pytest.mark.tier1
@pytest.mark.firmware_web
def test_f31_l1_03_offline_queue_fifo_order(
    repo_root: Path, c99_runner: C99Runner, tmp_path: Path
) -> None:
    """TC-F31-L1-03：断网入队 3 条消息后重连严格按 1->2->3 FIFO 顺序吐出。"""
    bin_path = _compile_c99_4g_binary(repo_root, c99_runner, tmp_path)
    res = c99_runner.run(bin_path, args=["queue_fifo"])
    assert res.returncode == 0, res.stderr


@pytest.mark.tier1
@pytest.mark.firmware_web
def test_f31_l1_04_queue_ack_reclaims_count_and_bytes(
    repo_root: Path, c99_runner: C99Runner, tmp_path: Path
) -> None:
    """TC-F31-L1-04：收到服务端 ACK 后平滑弹出队头并准确清零占用字节与条目计数。"""
    bin_path = _compile_c99_4g_binary(repo_root, c99_runner, tmp_path)
    res = c99_runner.run(bin_path, args=["queue_fifo"])
    assert res.returncode == 0, res.stderr


@pytest.mark.tier1
@pytest.mark.firmware_web
def test_f31_l1_05_downlink_ui_card_and_approval_request_decode(
    repo_root: Path, c99_runner: C99Runner, tmp_path: Path
) -> None:
    """TC-F31-L1-05：精确解析下行 ui.card 与 approval.request 的标识、摘要与选项数组。"""
    bin_path = _compile_c99_4g_binary(repo_root, c99_runner, tmp_path)
    res = c99_runner.run(bin_path, args=["downlink_decode"])
    assert res.returncode == 0, res.stderr


@pytest.mark.tier2
@pytest.mark.firmware_web
def test_f31_l2_01_full_queue_rejects_new_and_increments_overflow(
    repo_root: Path, c99_runner: C99Runner, tmp_path: Path
) -> None:
    """TC-F31-L2-01：满队列返回 BBP_ERR_QUEUE_FULL 并递增 overflow_count，绝不覆盖旧条目。"""
    bin_path = _compile_c99_4g_binary(repo_root, c99_runner, tmp_path)
    res = c99_runner.run(bin_path, args=["queue_full"])
    assert res.returncode == 0, res.stderr


@pytest.mark.tier2
@pytest.mark.firmware_web
def test_f31_l2_02_truncated_and_empty_json_rejected_cleanly(
    repo_root: Path, c99_runner: C99Runner, tmp_path: Path
) -> None:
    """TC-F31-L2-02：截断 JSON 与空串返回负错误码且解析器随后仍可用。"""
    bin_path = _compile_c99_4g_binary(repo_root, c99_runner, tmp_path)
    res = c99_runner.run(bin_path, args=["truncated_json"])
    assert res.returncode == 0, res.stderr


@pytest.mark.tier2
@pytest.mark.firmware_web
def test_f31_l2_03_asan_ubsan_clean_across_all_boundaries(
    repo_root: Path, c99_runner: C99Runner, tmp_path: Path
) -> None:
    """TC-F31-L2-03：启用 ASan 与 UBSan 执行全套边界测试零内存越界与泄漏。"""
    bin_path = _compile_c99_4g_binary(repo_root, c99_runner, tmp_path)
    res = c99_runner.run(bin_path, args=["all"])
    assert res.returncode == 0, res.stderr
    assert "AddressSanitizer" not in res.stderr
    assert "UndefinedBehaviorSanitizer" not in res.stderr


@pytest.mark.tier2
@pytest.mark.firmware_web
def test_f31_l2_04_unacked_disconnect_preserves_head_for_resend(
    repo_root: Path, c99_runner: C99Runner, tmp_path: Path
) -> None:
    """TC-F31-L2-04：吐出队头后未收 ACK 即断网重连，未确认条目保留在队列防丢。"""
    bin_path = _compile_c99_4g_binary(repo_root, c99_runner, tmp_path)
    res = c99_runner.run(bin_path, args=["unacked_preserve"])
    assert res.returncode == 0, res.stderr


@pytest.mark.tier2
@pytest.mark.firmware_web
def test_f31_l2_05_null_pointer_and_zero_capacity_rejected(
    repo_root: Path, c99_runner: C99Runner, tmp_path: Path
) -> None:
    """TC-F31-L2-05：向公开 C99 API 传入 NULL 与 cap==0 安全返回参数错误码。"""
    bin_path = _compile_c99_4g_binary(repo_root, c99_runner, tmp_path)
    res = c99_runner.run(bin_path, args=["null_and_zero"])
    assert res.returncode == 0, res.stderr


# ==============================================================================
# F32：户外 BLE 伴侣中继核（第 1 层 5 条 + 第 2 层 5 条）
# ==============================================================================


class _PipeBackedGattAdapter:
    """将 InMemoryGattPipe 双向分片能力桥接至伴侣虚拟外设的标准测试管道。"""

    def __init__(
        self,
        peripheral: Any,
        *,
        att_mtu: int = 100,
    ) -> None:
        comp = _companion()
        self.pipe = InMemoryGattPipe(att_mtu=att_mtu)
        self.transport = comp.InMemoryGattTransport(
            peripheral, initial_mtu=att_mtu, peripheral_max_mtu=att_mtu
        )
        self.peripheral = peripheral

    @property
    def att_mtu(self) -> int:
        return self.transport.att_mtu

    @property
    def is_connected(self) -> bool:
        return self.pipe.connected and self.transport.is_connected

    @property
    def discovered_services(self) -> dict[str, set[str]]:
        return self.transport.discovered_services

    async def connect(self) -> None:
        self.pipe.reconnect(att_mtu=self.transport.att_mtu)
        await self.transport.connect()

    async def disconnect(self) -> None:
        self.pipe.disconnect()
        await self.transport.disconnect()

    async def exchange_mtu(self, desired_mtu: int) -> int:
        agreed = await self.transport.exchange_mtu(desired_mtu)
        self.pipe.reconnect(att_mtu=agreed)
        return agreed

    async def discover_services(self) -> dict[str, set[str]]:
        return await self.transport.discover_services()

    async def subscribe(self, char_uuid: str, callback: Any) -> None:
        await self.transport.subscribe(char_uuid, callback)

    async def write_control(self, data: bytes) -> None:
        self.pipe.write_to_peripheral(data)
        await self.transport.write_control(data)

    async def write_data(self, data: bytes) -> None:
        self.pipe.write_to_peripheral(data)
        await self.transport.write_data(data)

    async def write_console(self, data: bytes) -> None:
        self.pipe.write_to_peripheral(data)
        await self.transport.write_console(data)

    async def read_characteristic(self, char_uuid: str | int) -> bytes:
        return await self.transport.read_characteristic(char_uuid)

    def register_disconnect_callback(self, callback: Any) -> None:
        self.transport.register_disconnect_callback(callback)


_DEFAULT_TEST_PSK = bytes.fromhex("22" * 32)


def _setup_ble_pair(
    *,
    att_mtu: int = 247,
    device_id: str = "bb-pendant-01",
    psk: bytes = _DEFAULT_TEST_PSK,
) -> tuple[Any, Any, Any, Any, Any]:
    """构造互连的自主 BBP-BLE 虚拟外设、InMemoryGattPipe 桥接管道与伴侣中继实例。"""
    comp = _companion()
    transport = comp.InMemoryGattTransport(initial_mtu=att_mtu, peripheral_max_mtu=att_mtu)
    peripheral = comp.VirtualBbpBlePeripheral(
        transport,
        device_id=device_id,
        psk=psk,
        chunk_yield_delay_s=0.002,
    )
    adapter = _PipeBackedGattAdapter(peripheral, att_mtu=att_mtu)
    peripheral.transport = adapter.transport
    adapter.transport.bind_peripheral(peripheral)
    hub_stub = comp.InMemoryBbpLiteHubStub()
    clip_store = comp.InMemoryClipStore()
    relay = comp.CompanionRelay(
        adapter,
        hub_stub,
        device_id=device_id,
        clip_store=clip_store,
        desired_mtu=att_mtu,
        io_timeout_s=2.0,
    )
    return adapter, peripheral, hub_stub, clip_store, relay


@pytest.mark.tier1
@pytest.mark.firmware_web
async def test_f32_l1_01_gatt_service_discovery_and_ping_status() -> None:
    """TC-F32-L1-01：通过内存 GATT 管道完成自主 BBP-BLE 服务 UUID 发现与 ping/status 探活。"""
    comp = _companion()
    _, _, _, _, relay = _setup_ble_pair()
    probe = await relay.connect_and_probe()

    svc_key = comp.normalize_uuid(comp.BBP_BLE_SERVICE_UUID)
    assert svc_key in probe.discovered_services
    chars = probe.discovered_services[svc_key]
    assert comp.normalize_uuid(comp.BBP_BLE_CONTROL_UUID) in chars
    assert comp.normalize_uuid(comp.BBP_BLE_DATA_UUID) in chars
    assert comp.normalize_uuid(comp.BBP_BLE_CONSOLE_UUID) in chars
    assert probe.status.battery_pct > 0
    assert probe.status.is_recovery is False
    assert relay.state == comp.RelayState.CONNECTED


@pytest.mark.tier1
@pytest.mark.firmware_web
async def test_f32_l1_02_ble_auth_v1_handshake_and_sealer_unlock() -> None:
    """TC-F32-L1-02：完成 bb-ble-auth-v1 双向 HKDF/HMAC 证明解锁并建立 AES-256-GCM 会话密封器。"""
    comp = _companion()
    psk = bytes.fromhex("33" * 32)
    _, peripheral, _, _, relay = _setup_ble_pair(psk=psk)
    await relay.connect_and_probe()
    auth_res = await relay.authenticate(psk)
    assert auth_res.unlocked is True
    assert relay.authenticated is True
    assert relay.sealer is not None
    assert relay.state == comp.RelayState.AUTHENTICATED

    # 验证基于 bb-ble-seal-v1 加密通道下发控制帧可被外设成功解封（首帧序号 0）
    seq = await relay.write_sealed_control(comp.BbpBleFrameType.PING, b"\x00\x00\x00\x01")
    assert seq == 0
    assert len(peripheral.received_sealed_frames) == 1


@pytest.mark.tier1
@pytest.mark.firmware_web
async def test_f32_l1_03_offline_clip_queue_chunked_pull() -> None:
    """TC-F32-L1-03：执行 QUERY_STATUS -> FETCH_SEGMENT -> 分片重组完整拉取离线 LC3 录音。"""
    comp = _companion()
    psk = bytes.fromhex("44" * 32)
    _, peripheral, _, clip_store, relay = _setup_ble_pair(psk=psk)
    raw_audio = comp.build_synthetic_lc3_frames(8, frame_bytes=40)
    peripheral.add_offline_segment(
        comp.VirtualOfflineSegment(segment_id=0, data=raw_audio, codec=comp.BbpLiteCodec.LC3)
    )

    await relay.connect_and_probe()
    await relay.authenticate(psk)
    res = await relay.sync_offline_queue()

    assert res.preempted is False
    assert len(res.clips) == 1
    assert res.clips[0].payload == raw_audio
    assert res.clips[0].total_bytes == len(raw_audio)
    assert len(clip_store.records) == 1


@pytest.mark.tier1
@pytest.mark.firmware_web
async def test_f32_l1_04_ack_clear_sent_only_after_verify_and_relay() -> None:
    """TC-F32-L1-04：三层校验落盘并经 BBP-Lite 转发模拟中枢后，发送 ACK_CLEAR 清空挂件队列。"""
    comp = _companion()
    psk = bytes.fromhex("55" * 32)
    _, peripheral, hub_stub, _, relay = _setup_ble_pair(psk=psk)
    raw_audio = comp.build_synthetic_lc3_frames(6, frame_bytes=40)
    peripheral.add_offline_segment(
        comp.VirtualOfflineSegment(segment_id=0, data=raw_audio, codec=comp.BbpLiteCodec.LC3)
    )

    await relay.connect_and_probe()
    await relay.authenticate(psk)
    res = await relay.sync_offline_queue()

    assert res.cleared is True
    assert peripheral.ack_clear_count == 1
    assert len(peripheral.segments) == 0
    assert len(hub_stub.received_turns) == 1
    assert hub_stub.received_turns[0].source == "offline_queue"


@pytest.mark.tier1
@pytest.mark.firmware_web
async def test_f32_l1_05_live_ptt_gesture_preempts_offline_sync() -> None:
    """TC-F32-L1-05：拉取途中收到 ptt_press 手势立即中止离线下载（零 ACK_CLEAR）并转发实时流。"""
    comp = _companion()
    psk = bytes.fromhex("66" * 32)
    _, peripheral, hub_stub, _, relay = _setup_ble_pair(att_mtu=100, psk=psk)
    large_offline = comp.build_synthetic_lc3_frames(30, frame_bytes=40)
    live_audio = comp.build_synthetic_lc3_frames(4, frame_bytes=40)
    peripheral.add_offline_segment(
        comp.VirtualOfflineSegment(segment_id=0, data=large_offline, codec=comp.BbpLiteCodec.LC3)
    )
    peripheral.chunk_yield_delay_s = 0.01

    await relay.connect_and_probe()
    await relay.authenticate(psk)

    async def _inject_ptt() -> None:
        await asyncio.sleep(0.03)
        await peripheral.trigger_ptt_burst(live_audio, frame_bytes=40)

    ptt_task = asyncio.create_task(_inject_ptt())
    res = await relay.sync_offline_queue()
    await ptt_task

    assert res.preempted is True
    assert res.cleared is False
    assert peripheral.ack_clear_count == 0
    assert len(peripheral.segments) == 1
    assert len(res.live_ptt_replies) == 1
    assert any(t.source == "live_ptt" for t in hub_stub.received_turns)


@pytest.mark.tier2
@pytest.mark.firmware_web
async def test_f32_l2_01_unauthenticated_queue_read_rejected_auth_required() -> None:
    """TC-F32-L2-01：未完成 bb-ble-auth-v1 直接试读队列精确收到 AuthRequiredError。"""
    comp = _companion()
    _, peripheral, _, _, relay = _setup_ble_pair()
    peripheral.add_offline_segment(
        comp.VirtualOfflineSegment(segment_id=0, data=comp.build_synthetic_lc3_frames(2))
    )
    await relay.connect_and_probe()

    with pytest.raises(comp.AuthRequiredError):
        await relay.request_segment_raw(0)


@pytest.mark.tier2
@pytest.mark.firmware_web
async def test_f32_l2_02_corrupted_device_proof_rejects_unlock_and_no_confirm() -> None:
    """TC-F32-L2-02：外设返回篡改证明时立即拒绝认证解锁且严禁发送伴侣确认帧。"""
    comp = _companion()
    psk = bytes.fromhex("77" * 32)
    adapter, peripheral, _, _, relay = _setup_ble_pair(psk=psk)
    peripheral.corrupt_next_proof = True
    await relay.connect_and_probe()

    with pytest.raises(comp.AuthVerificationError):
        await relay.authenticate(psk)
    assert relay.authenticated is False
    assert relay.sealer is None
    confirm_frames = [
        f
        for f in adapter.transport.control_write_history
        if len(f) >= 4
        and f[:2] == b"BB"
        and (f[2] & 0x0F) == int(comp.BbpBleFrameType.AUTH_PROOF)
    ]
    assert confirm_frames == []


@pytest.mark.tier2
@pytest.mark.firmware_web
async def test_f32_l2_03_disconnect_before_full_clip_never_sends_clear() -> None:
    """TC-F32-L2-03：未收满离线音频段即断连时绝不发送 ACK_CLEAR，完整保留外设录音。"""
    comp = _companion()
    psk = bytes.fromhex("88" * 32)
    adapter, peripheral, _, _, relay = _setup_ble_pair(att_mtu=100, psk=psk)
    raw_audio = comp.build_synthetic_lc3_frames(12, frame_bytes=40)
    peripheral.add_offline_segment(
        comp.VirtualOfflineSegment(segment_id=0, data=raw_audio, codec=comp.BbpLiteCodec.LC3)
    )

    await relay.connect_and_probe()
    await relay.authenticate(psk)
    adapter.transport.inject_disconnect_after_data_bytes(150)

    with pytest.raises(comp.GattDisconnectedError):
        await relay.sync_offline_queue()
    assert peripheral.ack_clear_count == 0
    assert len(peripheral.segments) == 1


@pytest.mark.tier2
@pytest.mark.firmware_web
async def test_f32_l2_04_minimum_att_mtu_100_fragmentation_and_below_rejected() -> None:
    """TC-F32-L2-04：验证 ATT_MTU=100（97B 上限）极限分片重组无损，且低于 100 被拒绝。"""
    comp = _companion()
    with pytest.raises(comp.AttMtuTooSmallError):
        comp.InMemoryGattTransport(initial_mtu=99)

    pipe = InMemoryGattPipe(att_mtu=100)
    assert pipe.max_payload_per_frame == 97
    sample_blob = bytes(i % 256 for i in range(250))
    frames = pipe.notify_to_central(sample_blob)
    assert [len(f) for f in frames] == [97, 97, 56]
    reassembled = b"".join(
        [
            pipe.read_from_peripheral_sync() or b"",
            pipe.read_from_peripheral_sync() or b"",
            pipe.read_from_peripheral_sync() or b"",
        ]
    )
    assert reassembled == sample_blob

    psk = bytes.fromhex("99" * 32)
    _, peripheral, _, _, relay = _setup_ble_pair(att_mtu=100, psk=psk)
    raw_audio = comp.build_synthetic_lc3_frames(15, frame_bytes=40)  # 600B > 97B
    peripheral.add_offline_segment(
        comp.VirtualOfflineSegment(segment_id=0, data=raw_audio, codec=comp.BbpLiteCodec.LC3)
    )
    await relay.connect_and_probe()
    await relay.authenticate(psk)
    res = await relay.sync_offline_queue()
    assert res.clips[0].payload == raw_audio


@pytest.mark.tier2
@pytest.mark.firmware_web
async def test_f32_l2_05_recovery_mode_aborts_normal_pull_and_reports_alert() -> None:
    """TC-F32-L2-05：外设声明恢复模式时立即中止常规证明与队列拉取并上报告警。"""
    comp = _companion()
    _, peripheral, hub_stub, _, relay = _setup_ble_pair()
    peripheral.set_recovery_mode(True)

    with pytest.raises(comp.RecoveryModeError):
        await relay.connect_and_probe()

    assert relay.state == comp.RelayState.RECOVERY_ALERT
    assert len(hub_stub.recovery_alerts) == 1
    assert hub_stub.recovery_alerts[0]["mode"] == int(comp.BbpBleDeviceMode.RECOVERY)
    with pytest.raises(comp.RecoveryModeError):
        await relay.authenticate(_DEFAULT_TEST_PSK)
