"""BotBod 纯自主 ESP32 原生固件配置红线、零外部寄生、安全防线与主机侧 C11+ASan/UBSan 回归测试。"""

from __future__ import annotations

import subprocess
from pathlib import Path

ESP32_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = ESP32_DIR.parents[1]
ASSETS_DIST = REPO_ROOT / "firmware" / "assets" / "dist"


def test_botbod_esp32_zero_external_wrapper_or_muse_dependency() -> None:
    """确认原生固件零 MUSE 源码引用、零 --wrap 链接器劫持、零外部子模块依赖。"""
    source_files = [
        p
        for p in ESP32_DIR.rglob("*")
        if p.is_file()
        and p.suffix in {".c", ".h", ".txt", ".cmake", ".yml", ".csv", ".defaults", ".sh", ".md"}
        and "build" not in p.parts
        and "managed_components" not in p.parts
    ]
    assert len(source_files) >= 14
    for path in source_files:
        text = path.read_text(encoding="utf-8")
        lower = text.lower()
        assert "muse-gadget-sdk" not in lower, f"发现上游子模块引用: {path}"
        assert "--wrap=" not in lower, f"原生工程禁止使用链接器 --wrap 劫持: {path}"
        assert "meta-muse" not in lower, f"发现旧适配器硬编码: {path}"


def test_botbod_esp32_partitions_and_sdkconfig_safety_baseline() -> None:
    """核验 32 MB 分区表严守 0x11000..0x1D000 NVS 保护红线、OTA 防回滚、禁重定向与思源黑体配置。"""
    parts = (ESP32_DIR / "partitions.csv").read_text(encoding="utf-8")
    assert "0x11000" in parts and "0xC000" in parts
    assert "0x1D000" in parts and "otadata" in parts
    assert "0x20000" in parts and "ota_0" in parts and "ota_1" in parts
    assert "bb_media" in parts and "0xC20000" in parts, "必须存在 0xC20000 只读 3D 媒体分区"

    sdk = (ESP32_DIR / "sdkconfig.defaults").read_text(encoding="utf-8")
    assert 'CONFIG_IDF_TARGET="esp32s3"' in sdk
    assert "CONFIG_PARTITION_TABLE_OFFSET=0x10000" in sdk
    assert "CONFIG_BOOTLOADER_APP_ROLLBACK_ENABLE=y" in sdk
    assert "CONFIG_MBEDTLS_EXTERNAL_MEM_ALLOC=y" in sdk, "mbedTLS 动态内存必须卸载至外部 PSRAM"
    assert "CONFIG_ESP_WIFI_STATIC_RX_BUFFER_NUM=8" in sdk
    assert "CONFIG_ESP_WIFI_STATIC_TX_BUFFER_NUM=8" in sdk
    assert "CONFIG_ESP_TLS_INSECURE=n" in sdk
    assert "CONFIG_LV_FONT_SOURCE_HAN_SANS_SC_16_CJK=n" in sdk
    assert "CONFIG_LV_FONT_MONTSERRAT_14=n" in sdk
    assert (ESP32_DIR / "main" / "botbod_font_zh.c").is_file(), "必须内嵌完整零缺字开源中文点阵字库"
    # 校验 18/22 px 字库覆盖常见高危审批/运维/金融高频样本且 0 缺字
    font_gen_src = (ESP32_DIR / "scripts" / "gen_ui_fonts.py").read_text(encoding="utf-8")
    for ch in "删除生产数据库命令重启服务银行转账购买订单项目仓库":
        assert ch in font_gen_src, f"高危审批高频汉字缺失: {ch}"
    assert "# CONFIG_BOTBOD_WAKEWORD_ENABLE is not set" in sdk

    net_src = (ESP32_DIR / "main" / "botbod_net_bbp.c").read_text(encoding="utf-8")
    assert ".disable_auto_redirect = true" in net_src, "携带认证头的配网请求必须显式禁止自动重定向"
    assert "/device_token/refresh" in net_src, "固件必须支持到期前自动刷新访问令牌"
    assert "s_audio_seq++" in net_src and "uint32_t seq_now = s_audio_seq++;" in net_src
    assert "send_bot_list_request()" in net_src, "连上中枢后须发起 bot.list 同步智能体"
    assert "WEBSOCKET_EVENT_ERROR" in net_src and "s_force_token_refresh" in net_src
    assert ".buffer_size = BOTBOD_WS_CLIENT_BUF_SIZE" in net_src, (
        "WS 客户端必须显式放大缓冲避免 1024 B 截断"
    )
    assert ".task_stack = BOTBOD_WS_CLIENT_TASK_STACK" in net_src, (
        "WS 客户端任务栈必须显式配置避免默认 4 KB 栈溢出"
    )
    assert "botbod_ws_reasm_feed(" in net_src and "botbod_ws_reasm_reset(" in net_src
    assert "s_ws_reasm_buf = heap_caps_calloc(" in net_src and "MALLOC_CAP_SPIRAM" in net_src
    assert "s_cached_hub_url" in net_src, "UI 线程读取中枢地址须走内存缓存避免跨栈碰 NVS"
    assert 'xTaskCreate(activate_and_connect_task, "bb_net_bbp"' in net_src, (
        "写 NVS 的网络任务必须使用内部 DRAM 栈避免 SPI Flash 关缓存断言宕机"
    )
    assert "esp_timer_start_once" in net_src, "重启指令必须异步延迟执行以免截断 @reboot ok 回执"
    assert "botbod_board_audio_write_rate(" in net_src, "下行 PCM 播放必须按帧头采样率适配"

    console_src = (ESP32_DIR / "main" / "botbod_serial_console.c").read_text(encoding="utf-8")
    assert 'xTaskCreate(console_task, "bb_console"' in console_src, (
        "写 NVS 的串口配网任务必须使用内部 DRAM 栈避免 SPI Flash 关缓存断言宕机"
    )
    assert "MALLOC_CAP_SPIRAM" not in console_src, "串口控制台任务栈严禁分配在外部 PSRAM"

    main_src = (ESP32_DIR / "main" / "app_main.c").read_text(encoding="utf-8")
    i18n_src = (ESP32_DIR / "main" / "botbod_i18n.c").read_text(encoding="utf-8")
    assert "esp_ota_mark_app_valid_cancel_rollback()" in main_src
    assert "BB_STR_TOAST_BTN_APPROVED" in main_src and "BB_STR_TOAST_BTN_DENIED" in main_src
    assert '"Approved via Button"' in i18n_src and '"Denied via Button"' in i18n_src
    assert "botbod_ui_set_lang_en(" in main_src, "语言设置须同步至 UI 核心双语状态"
    assert "botbod_i18n_set_lang(" in main_src, "语言设置须同步至可扩展多语言词典"
    assert "s_ui_expired_buf = heap_caps_calloc(" in main_src, "UI 任务审批数组须移出栈放 PSRAM"

    ui_core_src = (ESP32_DIR / "components" / "botbod_core" / "src" / "botbod_ui_core.c").read_text(
        encoding="utf-8"
    )
    assert '"Switched: %s"' in ui_core_src
    assert '"Approve [BOOT]"' in ui_core_src and '"Deny [PWR]"' in ui_core_src

    menu_src = (ESP32_DIR / "main" / "botbod_ui_menu.c").read_text(encoding="utf-8")
    assert "atomic_load(&s_on_home_page)" in menu_src, "主页判定须用原子变量禁止锁外调 LVGL"
    assert "rebuild_bot_buttons_locked()" in menu_src, "智能体按钮须随 bot.list 动态重建"
    assert "bb_tr(" in menu_src, "菜单界面须统一经由 botbod_i18n 键值词典渲染"
    for en_phrase in (
        "Avatar: Starling 466P HD",
        "Avatar: BotBod Pixel",
        "Rebooting device...",
        "Tap Again to Reboot",
        "Pairing credentials cleared",
        "Tap Again to Reset",
        "Action Approved",
        "Action Denied",
    ):
        assert en_phrase in i18n_src, f"固件英文词典缺少对应交互文案: {en_phrase}"

    board_src = (ESP32_DIR / "main" / "board_waveshare_s3_175c.c").read_text(encoding="utf-8")
    assert "bsp_audio_init(&i2s_16k_cfg)" in board_src, "板级初始化必须显式按 16 kHz 初始化 I2S"
    assert "probe_i2c_and_pmu_readonly" not in board_src, "正式固件源码中不得残留临时 I2C/PMU 探针"
    assert "lv_flush_finish_cb" not in board_src, "正式固件源码中不得残留临时刷屏调试计数回调"

    softap_src = (ESP32_DIR / "main" / "botbod_softap_mdns.c").read_text(encoding="utf-8")
    assert "WIFI_MODE_APSTA" in softap_src and "BotBod-Setup-" in softap_src
    assert "botbod_mdns_build_query(" in softap_src and "botbod_mdns_parse_response(" in softap_src
    assert (
        "botbod_portal_apply_form_lang(" in softap_src
        and "botbod_portal_wipe_form(" in softap_src
    )
    assert "MALLOC_CAP_SPIRAM" not in softap_src, "写 NVS 的配网 HTTP 门户任务栈禁止分配在 PSRAM"
    assert "hcfg.stack_size = 6144;" in softap_src, (
        "配网 HTTP 门户须保留 6144 B 内部栈防止 NVS/Wi-Fi 回调溢出"
    )
    assert "s_softap_mutex" in softap_src and "s_pending_auto_stop" in softap_src, (
        "SoftAP 启停与自动关停必须加互斥锁并从短栈 esp_timer 回调卸载至网络任务执行"
    )
    assert "botbod_softap_poll_auto_stop();" in net_src, (
        "网络任务循环须轮询消费 SoftAP 延迟关停标记"
    )


def test_botbod_esp32_host_c11_harness_with_sanitizers(tmp_path: Path) -> None:
    """主机侧以 C11 + ASan/UBSan 编译运行核心测试桩，验证设置、BBHD01、mDNS、SoftAP 与并发安全。"""
    import sys

    hub_src = str(REPO_ROOT / "hub" / "src")
    if hub_src not in sys.path:
        sys.path.insert(0, hub_src)
    from botbod_hub.network.mdns import build_mdns_response_packet

    mdns_pkt_file = tmp_path / "hub_mdns_resp.bin"
    mdns_pkt_file.write_bytes(
        build_mdns_response_packet(
            hostname="botbod.local",
            ipv4="192.168.50.88",
            port=8088,
        )
    )

    exe = tmp_path / "host_esp32_harness"
    cmd = [
        "cc",
        "-std=c11",
        "-Wall",
        "-Wextra",
        "-Werror",
        "-fsanitize=address,undefined",
        "-fno-omit-frame-pointer",
        f"-I{ESP32_DIR / 'components' / 'botbod_bbhd' / 'include'}",
        f"-I{ESP32_DIR / 'components' / 'botbod_core' / 'include'}",
        str(ESP32_DIR / "tests" / "host_esp32_harness.c"),
        str(ESP32_DIR / "components" / "botbod_bbhd" / "src" / "botbod_bbhd_engine.c"),
        str(ESP32_DIR / "components" / "botbod_bbhd" / "src" / "botbod_bbpix.c"),
        str(ESP32_DIR / "components" / "botbod_core" / "src" / "botbod_mdns_core.c"),
        str(ESP32_DIR / "components" / "botbod_core" / "src" / "botbod_portal_core.c"),
        str(ESP32_DIR / "components" / "botbod_core" / "src" / "botbod_prov_core.c"),
        str(ESP32_DIR / "components" / "botbod_core" / "src" / "botbod_ui_core.c"),
        str(ESP32_DIR / "components" / "botbod_core" / "src" / "botbod_ws_reasm.c"),
        "-lm",
        "-lpthread",
        "-o",
        str(exe),
    ]
    subprocess.run(cmd, check=True, capture_output=True, text=True)

    run_proc = subprocess.run(
        [
            str(exe),
            str(ASSETS_DIST / "botbod_idle.bbpix"),
            str(ASSETS_DIST / "starling_fluff_466.bbhd"),
            str(ASSETS_DIST / "starling_fluff_466_jpg.bbhd"),
            str(mdns_pkt_file),
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    assert "PASS: botbod-esp32 host C99 harness" in run_proc.stdout


def test_botbod_bbdv_codec_c11_sanitizers(tmp_path: Path) -> None:
    """主机侧以 C11 + ASan/UBSan 实测 BBDV01 差分流编解码器正反例与越界防御。"""
    import sys

    avatar3d_dir = str(REPO_ROOT / "firmware" / "assets" / "avatar3d")
    if avatar3d_dir not in sys.path:
        sys.path.insert(0, avatar3d_dir)
    import numpy as np
    import pack_bbdv
    from PIL import Image

    # 1. 构造 3 帧 466x466 合成 3D 测试序列（含纯黑底、发光球体位移、重复色块与局部渐变）
    frames_root = tmp_path / "frames"
    idle_dir = frames_root / "idle"
    idle_dir.mkdir(parents=True)
    circle_mask = pack_bbdv._build_circle_mask(466, 466)
    expected_rgb565: list[bytes] = []
    encoded_frames: list[dict[str, object]] = []
    ref_2d = None
    for idx in range(3):
        arr = np.zeros((466, 466, 3), dtype=np.uint8)
        cx, cy = 233 + idx * 12, 233 - idx * 6
        yy, xx = np.ogrid[:466, :466]
        mask = (xx - cx) ** 2 + (yy - cy) ** 2 <= 96**2
        arr[mask, 0] = 60 + idx * 30
        arr[mask, 1] = 180
        arr[mask, 2] = 240
        # 制造 1 条连续同色带与 1 条高对比斜纹，同时覆盖 RUN 与 LIT 操作码
        arr[200:212, 160 + idx * 4 : 300 + idx * 4] = (255, 209, 102)
        for k in range(32):
            arr[240 + k, 180 + k] = ((k * 7) & 0xFF, 200, 120)
        png_path = idle_dir / f"frame_{idx:04d}.png"
        Image.fromarray(arr, mode="RGB").save(png_path)
        u16_2d = pack_bbdv.png_to_rgb565_u16(
            png_path, edge=466, circle_mask=circle_mask, black_floor=6
        )
        expected_rgb565.append(u16_2d.tobytes())
        is_key = idx == 0
        payload, dirty = pack_bbdv.encode_bbdv_frame(u16_2d, None if is_key else ref_2d)
        encoded_frames.append(
            {
                "payload": payload,
                "dirty": dirty,
                "flags": pack_bbdv.BBDV_FRAME_KEYFRAME if is_key else 0,
            }
        )
        ref_2d = u16_2d

    # 追加无缝闭环尾帧（F_2 -> F_0 差分帧），验证回绕续解第 1 帧免重解关键帧且零像素误差
    f0_2d = np.frombuffer(expected_rgb565[0], dtype=np.uint16).reshape((466, 466))
    wrap_payload, wrap_dirty = pack_bbdv.encode_bbdv_frame(f0_2d, ref_2d)
    encoded_frames.append(
        {
            "payload": wrap_payload,
            "dirty": wrap_dirty,
            "flags": 0,
        }
    )

    pack_bytes = pack_bbdv.build_bbdv_pack_bytes(
        pack_id="bod-test-3d",
        width=466,
        height=466,
        fps=60,
        clips=[
            {
                "state_id": 0,
                "flags": pack_bbdv.BBDV_CLIP_LOOP | pack_bbdv.BBDV_CLIP_SEAMLESS_LOOP,
                "start_frame": 0,
                "frame_count": 4,
            }
        ],
        frames=encoded_frames,
    )
    bbdv_path = tmp_path / "synth_466.bbdv"
    bbdv_path.write_bytes(pack_bytes)
    ref_path = tmp_path / "expected_frames.bin"
    ref_path.write_bytes(b"".join(expected_rgb565))

    # 2. 编译 C11 + ASan/UBSan 专用正反例测试驱动，逐像素比对并注入 7 类畸形流
    harness_c = tmp_path / "test_bbdv_c11.c"
    harness_c.write_text(
        r"""
#include "botbod_bbdv.h"
#include "botbod_bbhd_engine.h"
#include <assert.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

typedef struct {
    const uint8_t *buf;
    size_t len;
} mem_src_t;

static bool mem_read_cb(uint32_t off, void *dst, size_t len, void *ctx) {
    const mem_src_t *s = (const mem_src_t *)ctx;
    if ((size_t)off > s->len || len > s->len - (size_t)off) return false;
    memcpy(dst, s->buf + off, len);
    return true;
}

static uint8_t *load_file(const char *path, size_t *out_len) {
    FILE *fp = fopen(path, "rb");
    assert(fp != NULL);
    fseek(fp, 0, SEEK_END);
    long n = ftell(fp);
    assert(n > 0);
    fseek(fp, 0, SEEK_SET);
    uint8_t *buf = (uint8_t *)malloc((size_t)n);
    assert(buf != NULL);
    assert(fread(buf, 1, (size_t)n, fp) == (size_t)n);
    fclose(fp);
    *out_len = (size_t)n;
    return buf;
}

int main(int argc, char **argv) {
    assert(argc == 3);
    size_t pack_sz = 0, ref_sz = 0;
    uint8_t *pack = load_file(argv[1], &pack_sz);
    uint8_t *ref = load_file(argv[2], &ref_sz);

    mem_src_t src = {pack, pack_sz};
    botbod_bbdv_header_t hdr;
    botbod_bbdv_frame_desc_t frames[16];
    assert(botbod_bbdv_open(mem_read_cb, &src, pack_sz, &hdr, frames, 16));
    assert(hdr.width == 466u && hdr.height == 466u && hdr.frame_count == 4u);
    assert(strcmp(hdr.pack_id, "bod-test-3d") == 0);
    const botbod_bbdv_clip_desc_t *clip = botbod_bbdv_find_clip(&hdr, 0u);
    assert(clip != NULL && clip->frame_count == 4u);
    assert((clip->flags & BOTBOD_BBDV_CLIP_SEAMLESS_LOOP) != 0u);

    const size_t fb_bytes = 466u * 466u * 2u;
    assert(ref_sz == fb_bytes * 3u);
    uint16_t *fb = (uint16_t *)calloc(466u * 466u, sizeof(uint16_t));
    assert(fb != NULL);
    for (uint32_t i = 0; i < 3u; ++i) {
        const botbod_bbdv_frame_desc_t *fd = &frames[i];
        bool is_key = (fd->flags & BOTBOD_BBDV_FRAME_KEYFRAME) != 0u;
        assert(botbod_bbdv_decode_frame(pack + fd->data_offset, fd->data_bytes,
                                        is_key, true, fd->data_crc32,
                                        fb, 466u, 466u));
        assert(memcmp(fb, ref + (size_t)i * fb_bytes, fb_bytes) == 0);
    }
    /* 解码无缝闭环尾帧（第 3 帧）必须精确还原第 0 帧，随后跳过第 0 帧直接续解第 1 帧必须 0 误差 */
    assert((frames[3].flags & BOTBOD_BBDV_FRAME_KEYFRAME) == 0u);
    assert(botbod_bbdv_decode_frame(pack + frames[3].data_offset, frames[3].data_bytes,
                                    false, true, frames[3].data_crc32,
                                    fb, 466u, 466u));
    assert(memcmp(fb, ref, fb_bytes) == 0);
    assert(botbod_bbdv_decode_frame(pack + frames[1].data_offset, frames[1].data_bytes,
                                    false, true, frames[1].data_crc32,
                                    fb, 466u, 466u));
    assert(memcmp(fb, ref + fb_bytes, fb_bytes) == 0);

    /* 反例 1：破坏魔数 */
    uint8_t *bad = (uint8_t *)malloc(pack_sz);
    memcpy(bad, pack, pack_sz);
    bad[0] = 'X';
    mem_src_t bad_src = {bad, pack_sz};
    assert(!botbod_bbdv_open(mem_read_cb, &bad_src, pack_sz, &hdr, frames, 16));

    /* 反例 2：篡改头部宽高（破坏头 CRC） */
    memcpy(bad, pack, pack_sz);
    bad[12] ^= 0x55u;
    assert(!botbod_bbdv_open(mem_read_cb, &bad_src, pack_sz, &hdr, frames, 16));

    /* 反例 3：篡改索引表载荷（触发 table_crc32 拦截） */
    memcpy(bad, pack, pack_sz);
    bad[hdr.frame_table_offset + 4] ^= 0x01u;
    assert(!botbod_bbdv_open(mem_read_cb, &bad_src, pack_sz, &hdr, frames, 16));

    /* 反例 4：截断流源尺寸 */
    mem_src_t short_src = {pack, pack_sz - 10u};
    assert(!botbod_bbdv_open(mem_read_cb, &short_src, pack_sz - 10u, &hdr, frames, 16));

    /* 反例 5：篡改帧载荷触发 payload CRC32 拦截 */
    const botbod_bbdv_frame_desc_t *fd0 = &frames[0];
    assert(!botbod_bbdv_decode_frame(pack + fd0->data_offset, fd0->data_bytes,
                                     true, true, fd0->data_crc32 ^ 1u,
                                     fb, 466u, 466u));

    /* 反例 6：截断的 LIT 操作码（0xC0|39 声明 40 像素需 80 B 但后继仅 3 B） */
    uint8_t trunc_lit[4] = {0xC0u | 39u, 0x11u, 0x22u, 0x33u};
    assert(!botbod_bbdv_decode_frame(trunc_lit, sizeof(trunc_lit),
                                     false, false, 0u, fb, 466u, 466u));

    /* 反例 7：超屏像素溢出（0xFF EXT_SKIP 跳 65535 * 4 次超出 466*466=217156） */
    uint8_t overflow_skip[12] = {
        0xFFu, 0xFFu, 0xFFu,
        0xFFu, 0xFFu, 0xFFu,
        0xFFu, 0xFFu, 0xFFu,
        0xFFu, 0xFFu, 0xFFu,
    };
    assert(!botbod_bbdv_decode_frame(overflow_skip, sizeof(overflow_skip),
                                     true, false, 0u, fb, 466u, 466u));

    /* 反例 8：out_frames == NULL 时也须校验剪辑首帧含 KEYFRAME（重算双 CRC） */
    assert(botbod_bbdv_open(mem_read_cb, &src, pack_sz, &hdr, NULL, 0u));
    memcpy(bad, pack, pack_sz);
    /* 清除第 0 帧 flags 字段（帧描述符偏移 +12）的 KEYFRAME 位 */
    size_t f0_flags_off = (size_t)hdr.frame_table_offset + 12u;
    bad[f0_flags_off] &= (uint8_t)(~BOTBOD_BBDV_FRAME_KEYFRAME);
    uint32_t new_tcrc = botbod_bbhd_crc32(bad + BOTBOD_BBDV_HEADER_BYTES,
                                          (size_t)hdr.data_offset - BOTBOD_BBDV_HEADER_BYTES);
    bad[36] = (uint8_t)(new_tcrc & 0xFFu);
    bad[37] = (uint8_t)((new_tcrc >> 8) & 0xFFu);
    bad[38] = (uint8_t)((new_tcrc >> 16) & 0xFFu);
    bad[39] = (uint8_t)((new_tcrc >> 24) & 0xFFu);
    uint32_t new_hcrc = botbod_bbhd_crc32(bad, 60u);
    bad[60] = (uint8_t)(new_hcrc & 0xFFu);
    bad[61] = (uint8_t)((new_hcrc >> 8) & 0xFFu);
    bad[62] = (uint8_t)((new_hcrc >> 16) & 0xFFu);
    bad[63] = (uint8_t)((new_hcrc >> 24) & 0xFFu);
    assert(!botbod_bbdv_open(mem_read_cb, &bad_src, pack_sz, &hdr, NULL, 0u));
    assert(!botbod_bbdv_open(mem_read_cb, &bad_src, pack_sz, &hdr, frames, 16u));

    free(bad);
    free(fb);
    free(pack);
    free(ref);
    printf("PASS: BBDV01 C11 codec positive & negative tests\n");
    return 0;
}
""",
        encoding="utf-8",
    )

    exe = tmp_path / "test_bbdv_c11"
    subprocess.run(
        [
            "cc",
            "-std=c11",
            "-Wall",
            "-Wextra",
            "-Werror",
            "-fsanitize=address,undefined",
            "-fno-omit-frame-pointer",
            f"-I{ESP32_DIR / 'components' / 'botbod_bbhd' / 'include'}",
            str(harness_c),
            str(ESP32_DIR / "components" / "botbod_bbhd" / "src" / "botbod_bbdv.c"),
            str(ESP32_DIR / "components" / "botbod_bbhd" / "src" / "botbod_bbhd_engine.c"),
            "-lm",
            "-o",
            str(exe),
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    proc = subprocess.run(
        [str(exe), str(bbdv_path), str(ref_path)],
        check=True,
        capture_output=True,
        text=True,
    )
    assert "PASS: BBDV01 C11 codec" in proc.stdout


def test_bbdv01_three_stage_clip_bc1_roundtrip_and_negative_bounds(tmp_path: Path) -> None:
    """验证 BBDV01 三段式剪辑 BC1 打包、同源 C11 闭环/Outro 往返与非法边界拒收。"""
    import importlib.util
    import json
    import struct
    import zlib

    import numpy as np
    import pytest
    from PIL import Image

    pack_mod_path = REPO_ROOT / "firmware" / "assets" / "avatar3d" / "pack_bbdv.py"
    spec = importlib.util.spec_from_file_location("pack_bbdv_3stage", pack_mod_path)
    assert spec and spec.loader
    pack_bbdv = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(pack_bbdv)

    frames_root = tmp_path / "frames_3stage"
    yy, xx = np.ogrid[:466, :466]

    def _save_ball(path: Path, dx: int, dy: int, r_col: int, g_col: int, b_col: int) -> None:
        arr = np.zeros((466, 466, 3), dtype=np.uint8)
        cx, cy = 233 + dx, 233 + dy
        mask = (xx - cx) ** 2 + (yy - cy) ** 2 <= 88**2
        arr[mask, 0] = r_col
        arr[mask, 1] = g_col
        arr[mask, 2] = b_col
        path.parent.mkdir(parents=True, exist_ok=True)
        Image.fromarray(arr, mode="RGB").save(path)

    # 构造全部 6 个剪辑目录，其中 waking 采用三段式（Intro=2, Loop=4, Outro=2）
    for _sid, cname, _is_loop in pack_bbdv.CLIP_ORDER:
        cdir = frames_root / cname
        if cname == "waking":
            # 0..1 Intro, 2..5 Loop, 6..7 Outro
            coords = [
                (0, 0),
                (6, -3),
                (12, -6),
                (18, -2),
                (14, 6),
                (8, 2),
                (6, -3),
                (0, 0),
            ]
            for idx, (dx, dy) in enumerate(coords):
                _save_ball(cdir / f"frame_{idx:04d}.png", dx, dy, 90 + idx * 14, 210, 245)
        else:
            for idx in range(3):
                _save_ball(cdir / f"frame_{idx:04d}.png", idx * 4, 0, 120, 180 + idx * 15, 240)

    (frames_root / "clips_meta.json").write_text(
        json.dumps(
            {
                "clips": {
                    "waking": {
                        "total_frames": 8,
                        "intro_frames": 2,
                        "loop_frames": 4,
                        "outro_frames": 2,
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    out_bbdv = tmp_path / "three_stage_test.bbdv"
    rep = pack_bbdv.pack_frames_dir(
        frames_root,
        out_bbdv,
        pack_id="starling-fluff",
        edge=466,
        fps=60,
        codec="bc1",
        bc1_rmse=2.8,
        idle_pose_axis=True,
        smooth_loop_tail=2,
        verify_c=True,
    )
    assert rep["c_verified"]["three_stage_clips_verified"] == 1
    waking_clip = next(c for c in rep["clips"] if c["name"] == "waking")
    assert (waking_clip["flags"] & pack_bbdv.BBDV_CLIP_THREE_STAGE) != 0
    assert waking_clip["loop_start_rel"] == 2
    assert waking_clip["loop_end_rel"] == 6
    assert waking_clip["frame_count"] == 9  # 2 intro + 4 loop + 1 wrap + 2 outro

    # 反例：篡改 loop_end_rel >= frame_count - 1（缺少 Outro）并重算双 CRC，C11 须拒收
    raw = bytearray(out_bbdv.read_bytes())
    waking_idx = next(i for i, c in enumerate(rep["clips"]) if c["name"] == "waking")
    clip_off = pack_bbdv.BBDV_HEADER_BYTES + waking_idx * pack_bbdv.BBDV_CLIP_DESC_BYTES
    # 将 loop_end_rel 篡改为 frame_count - 1 = 8，使 loop_end_rel + 1 >= frame_count
    struct.pack_into("<HH", raw, clip_off + 12, 2, 8)
    data_off = struct.unpack_from("<I", raw, 32)[0]
    new_tcrc = zlib.crc32(raw[pack_bbdv.BBDV_HEADER_BYTES : data_off]) & 0xFFFFFFFF
    struct.pack_into("<I", raw, 36, new_tcrc)
    new_hcrc = zlib.crc32(raw[:60]) & 0xFFFFFFFF
    struct.pack_into("<I", raw, 60, new_hcrc)

    bad_path = tmp_path / "bad_three_stage.bbdv"
    bad_path.write_bytes(bytes(raw))
    with pytest.raises(pack_bbdv.BbdvValidationError) as exc:
        pack_bbdv.verify_bbdv_with_c_decoder(bytes(raw), [], tmp_path / "c_neg_build")
    assert exc.value.reason == "c_open_failed"


def test_bbdv01_bc1_static_dedup_and_mmu_hot_intro(tmp_path: Path) -> None:
    """验证 BC1 静止块零冗余跳过、跨剪辑相同首帧内容去重与硬件 MMU 热点前置排布。"""
    import importlib.util
    import struct

    import numpy as np
    from PIL import Image

    pack_mod_path = REPO_ROOT / "firmware" / "assets" / "avatar3d" / "pack_bbdv.py"
    spec = importlib.util.spec_from_file_location("pack_bbdv_mmu_hot", pack_mod_path)
    assert spec and spec.loader
    pack_bbdv = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(pack_bbdv)

    frames_root = tmp_path / "frames_mmu_hot"
    yy, xx = np.ogrid[:128, :128]
    # 构造带有渐变毛绒纹理的固定基准图（确保 BC1 存在固有量化误差以实测静止块不误重编）
    base = np.zeros((128, 128, 3), dtype=np.uint8)
    mask = (xx - 64) ** 2 + (yy - 64) ** 2 <= 44**2
    base[:, :, 0] = np.where(mask, (90 + (xx * 3 + yy * 2) % 130).astype(np.uint8), 0)
    base[:, :, 1] = np.where(mask, (70 + (xx * 5 + yy) % 120).astype(np.uint8), 0)
    base[:, :, 2] = np.where(mask, (60 + (xx + yy * 4) % 110).astype(np.uint8), 0)

    def _save_arr(path: Path, arr: np.ndarray) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        Image.fromarray(arr, mode="RGB").save(path)

    for _sid, cname, _is_loop in pack_bbdv.CLIP_ORDER:
        cdir = frames_root / cname
        # 第 0 帧全态共享同一基准图（测试去重）；第 1 帧在 idle_blink/waking 完全静止或微动
        _save_arr(cdir / "frame_0000.png", base)
        for idx in range(1, 4):
            arr = base.copy()
            if cname != "idle":
                shift = idx * 4
                arr[50:66, 50 + shift : 66 + shift, 0] = 240
            _save_arr(cdir / f"frame_{idx:04d}.png", arr)
    # 额外添加 idle_blink，其中第 1 帧与第 0 帧 100% 静止相同
    bdir = frames_root / "idle_blink"
    _save_arr(bdir / "frame_0000.png", base)
    _save_arr(bdir / "frame_0001.png", base)
    closed = base.copy()
    closed[54:62, 46:82, :] = 35
    _save_arr(bdir / "frame_0002.png", closed)
    _save_arr(bdir / "frame_0003.png", base)

    out_bbdv = tmp_path / "mmu_hot_test.bbdv"
    rep = pack_bbdv.pack_frames_dir(
        frames_root,
        out_bbdv,
        pack_id="starling-fluff",
        edge=128,
        fps=60,
        codec="bc1",
        bc1_rmse=3.4,
        idle_pose_axis=True,
        mmu_hot_intro=2,
        verify_c=True,
    )
    assert rep["dedup_saved_bytes"] > 0
    assert rep["c_verified"]["verified_frames"] == rep["frame_count"]

    raw = out_bbdv.read_bytes()
    ft_off = pack_bbdv.BBDV_HEADER_BYTES + len(rep["clips"]) * pack_bbdv.BBDV_CLIP_DESC_BYTES
    blink_clip = next(c for c in rep["clips"] if c["name"] == "idle_blink")
    blink_f1_off, blink_f1_len = struct.unpack_from(
        "<II", raw, ft_off + (blink_clip["start_frame"] + 1) * pack_bbdv.BBDV_FRAME_DESC_BYTES
    )
    # 与首帧完全静止相同的第 1 帧必须纯 SKIP（仅需几字节，绝不误重编数 KB）
    assert blink_f1_len <= 16 and blink_f1_off > 0

    # 验证 mmu_hot_intro=2 生效：working 起势第 1 帧的物理偏移应早于 waking 第 3 帧（非热区帧）
    waking_clip = next(c for c in rep["clips"] if c["name"] == "waking")
    working_clip = next(c for c in rep["clips"] if c["name"] == "working")
    waking_f3_off, _ = struct.unpack_from(
        "<II", raw, ft_off + (waking_clip["start_frame"] + 3) * pack_bbdv.BBDV_FRAME_DESC_BYTES
    )
    working_f1_off, _ = struct.unpack_from(
        "<II", raw, ft_off + (working_clip["start_frame"] + 1) * pack_bbdv.BBDV_FRAME_DESC_BYTES
    )
    assert working_f1_off < waking_f3_off


def test_bbdv01_24_slots_expanded_and_legacy_compat(tmp_path: Path) -> None:
    """验证 BBDV01 扩容至 24 槽位、16 组活体包打包/C11精确查找、工作子动作去重与超限拒收。"""
    import importlib.util
    import json

    import numpy as np
    import pytest
    from PIL import Image

    pack_mod_path = REPO_ROOT / "firmware" / "assets" / "avatar3d" / "pack_bbdv.py"
    spec = importlib.util.spec_from_file_location("pack_bbdv_24", pack_mod_path)
    assert spec and spec.loader
    pack_bbdv = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(pack_bbdv)

    frames_root = tmp_path / "frames_16"
    yy, xx = np.ogrid[:96, :96]

    def _make_img(r_val: int, g_val: int, b_val: int, dx: int = 0) -> np.ndarray:
        arr = np.zeros((96, 96, 3), dtype=np.uint8)
        m = (xx - (48 + dx)) ** 2 + (yy - 48) ** 2 <= 28**2
        arr[m, 0] = r_val
        arr[m, 1] = g_val
        arr[m, 2] = b_val
        return arr

    idle_hub = _make_img(220, 200, 180, 0)
    work_hub = _make_img(150, 210, 235, 0)

    def _save(p: Path, arr: np.ndarray) -> None:
        p.parent.mkdir(parents=True, exist_ok=True)
        Image.fromarray(arr, mode="RGB").save(p)

    # 1. 构建 16 组活体剪辑（0..15），其中 working 为三段式且 work_coffee/work_ponder 共享 work_hub
    all_names = (
        [name for _, name, _ in pack_bbdv.CLIP_ORDER]
        + ["idle_blink"]
        + [name for _, name, _ in pack_bbdv.EXTENDED_CLIP_ORDER]
    )
    for idx_c, cname in enumerate(all_names):
        cdir = frames_root / cname
        if cname == "working":
            seq = [
                idle_hub,
                _make_img(180, 205, 210, 2),
                work_hub,
                _make_img(150, 210, 235, 4),
                _make_img(150, 210, 235, -4),
                work_hub,
                _make_img(180, 205, 210, -2),
                idle_hub,
            ]
            for fi, arr in enumerate(seq):
                _save(cdir / f"frame_{fi:04d}.png", arr)
        elif cname in ("work_coffee", "work_ponder"):
            _save(cdir / "frame_0000.png", work_hub)
            dx_w = 3 if cname == "work_coffee" else -3
            _save(cdir / "frame_0001.png", _make_img(160, 220, 240, dx_w))
            _save(cdir / "frame_0002.png", work_hub)
        else:
            _save(cdir / "frame_0000.png", idle_hub)
            b_val = 170 + (idx_c * 5) % 60
            _save(cdir / "frame_0001.png", _make_img(220, 190, b_val, (idx_c % 5) - 2))
            _save(cdir / "frame_0002.png", idle_hub)

    (frames_root / "clips_meta.json").write_text(
        json.dumps(
            {
                "clips": {
                    "working": {
                        "state_id": 2,
                        "is_loop": True,
                        "intro_frames": 2,
                        "loop_frames": 4,
                        "outro_frames": 2,
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    out_bbdv = tmp_path / "life16.bbdv"
    rep = pack_bbdv.pack_frames_dir(
        frames_root,
        out_bbdv,
        pack_id="life-sprite-16",
        edge=96,
        fps=60,
        codec="bc1",
        bc1_rmse=2.8,
        mmu_hot_intro=2,
        verify_c=True,
    )
    assert rep["clip_count"] == 16
    assert rep["c_verified"]["verified_frames"] == rep["frame_count"]
    assert rep["c_verified"]["three_stage_clips_verified"] == 1
    assert rep["dedup_saved_bytes"] > 0

    # 2. 验证精确查找与满 24 槽位上限/25 槽位越界拦截（C11 + ASan/UBSan）
    harness_c = tmp_path / "test_bbdv_24.c"
    harness_c.write_text(
        r"""
#include "botbod_bbdv.h"
#include <assert.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

typedef struct { const uint8_t *buf; size_t len; } mem_t;
static bool rcb(uint32_t off, void *dst, size_t len, void *ctx) {
    const mem_t *m = (const mem_t *)ctx;
    if ((size_t)off > m->len || len > m->len - (size_t)off) return false;
    memcpy(dst, m->buf + off, len);
    return true;
}

int main(int argc, char **argv) {
    assert(argc == 2);
    FILE *fp = fopen(argv[1], "rb");
    assert(fp);
    fseek(fp, 0, SEEK_END);
    long n = ftell(fp);
    fseek(fp, 0, SEEK_SET);
    uint8_t *buf = (uint8_t *)malloc((size_t)n);
    assert(buf && fread(buf, 1, (size_t)n, fp) == (size_t)n);
    fclose(fp);

    mem_t src = {buf, (size_t)n};
    botbod_bbdv_header_t hdr;
    botbod_bbdv_frame_desc_t *fdescs = (botbod_bbdv_frame_desc_t *)calloc(256, sizeof(*fdescs));
    assert(botbod_bbdv_open(rcb, &src, (size_t)n, &hdr, fdescs, 256));
    assert(hdr.clip_count == 16u);
    for (uint16_t sid = 0u; sid < 16u; ++sid) {
        const botbod_bbdv_clip_desc_t *c = botbod_bbdv_find_clip_exact(&hdr, sid);
        assert(c != NULL && c->state_id == sid);
    }
    /* 未定义槽位 16..23 精确查找必须返回 NULL，而兼容接口回退第 0 剪辑 */
    assert(botbod_bbdv_find_clip_exact(&hdr, 16u) == NULL);
    assert(botbod_bbdv_find_clip_exact(&hdr, 23u) == NULL);
    assert(botbod_bbdv_find_clip(&hdr, 16u) == &hdr.clips[0]);

    /* 验证三段式 working 的 loop_start_rel 帧被编码为独立关键帧，保障工作子动作无痕回归零漂移 */
    const botbod_bbdv_clip_desc_t *wk = botbod_bbdv_find_clip_exact(&hdr, BOTBOD_BBDV_CLIP_WORKING);
    assert(wk != NULL && (wk->flags & BOTBOD_BBDV_CLIP_THREE_STAGE) != 0u);
    assert((fdescs[wk->start_frame + wk->loop_start_rel].flags & BOTBOD_BBDV_FRAME_KEYFRAME) != 0u);

    free(fdescs);
    free(buf);
    printf("PASS: BBDV01 24-slot expansion\n");
    return 0;
}
""",
        encoding="utf-8",
    )
    exe = tmp_path / "test_bbdv_24"
    subprocess.run(
        [
            "cc",
            "-std=c11",
            "-Wall",
            "-Wextra",
            "-Werror",
            "-fsanitize=address,undefined",
            "-fno-omit-frame-pointer",
            f"-I{ESP32_DIR / 'components' / 'botbod_bbhd' / 'include'}",
            str(harness_c),
            str(ESP32_DIR / "components" / "botbod_bbhd" / "src" / "botbod_bbdv.c"),
            str(ESP32_DIR / "components" / "botbod_bbhd" / "src" / "botbod_bbhd_engine.c"),
            "-lm",
            "-o",
            str(exe),
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    proc = subprocess.run([str(exe), str(out_bbdv)], check=True, capture_output=True, text=True)
    assert "PASS: BBDV01 24-slot expansion" in proc.stdout

    # 3. 超出 24 槽位上限必须被打包器直接拦截
    dummy_frame = {
        "payload": b"\x00",
        "flags": pack_bbdv.BBDV_FRAME_KEYFRAME,
        "dirty": (0, 0, 2, 2),
    }
    too_many_clips = [
        {"state_id": i, "flags": 0, "start_frame": 0, "frame_count": 1}
        for i in range(pack_bbdv.BBDV_MAX_CLIPS + 1)
    ]
    with pytest.raises(pack_bbdv.BbdvValidationError) as exc_many:
        pack_bbdv.build_bbdv_pack_bytes(
            pack_id="too-many",
            width=16,
            height=16,
            fps=60,
            clips=too_many_clips,
            frames=[dummy_frame],
        )
    assert exc_many.value.reason == "too_many_clips"


def test_life_director_c11_sanitizers_behavior_and_edge_cases(tmp_path: Path) -> None:
    """以 C11+ASan/UBSan 深度验证生命行为导演（眨眼、冷却防重、长空闲调权、互动与工作插播）。"""
    harness_c = tmp_path / "test_life_director.c"
    harness_c.write_text(
        r"""
#include "botbod_life_director.h"
#include <assert.h>
#include <stdio.h>
#include <string.h>

int main(void) {
    /* 1. 既有 7 态老包（0..6）兼容降级测试：不得开启扩展行为 */
    botbod_life_director_t legacy;
    botbod_life_director_init(&legacy, 0x7Fu, true, 0u, 1000LL);
    assert(!botbod_life_director_is_enhanced(&legacy));
    assert(botbod_life_director_has_clip(&legacy, BOTBOD_BBDV_CLIP_IDLE_BLINK));
    assert(!botbod_life_director_has_clip(&legacy, BOTBOD_BBDV_CLIP_TOUCH_PET));
    uint16_t out = 0xFFFFu;
    assert(!botbod_life_director_on_pet(&legacy, false, 2000LL, &out));
    assert(!botbod_life_director_on_startle(&legacy, BOTBOD_STARTLE_SHAKE, 2000LL, &out));
    assert(!botbod_life_director_on_flip(&legacy, 2000LL, &out));
    assert(botbod_life_director_on_working_loop_end(&legacy, 5000LL, true)
           == BOTBOD_BBDV_CLIP_WORKING);

    /* 2. 16 槽位活体精灵全行为统计与防重复检验 */
    uint32_t mask16 = (1u << 16) - 1u;
    /* 冷启首次眨眼与首次破待机同样须严格位于克制区间内（[3.2, 7.2]s 与 [22, 45]s） */
    for (uint32_t s = 1u; s <= 64u; ++s) {
        botbod_life_director_t d0;
        botbod_life_director_init(&d0, mask16, false, s * 2654435761u, 10000LL);
        assert(d0.next_blink_ms >= 13200LL && d0.next_blink_ms <= 17200LL);
        assert(d0.next_idle_act_ms >= 32000LL && d0.next_idle_act_ms <= 55000LL);
    }
    botbod_life_director_t d;
    botbod_life_director_init(&d, mask16, false, 0x13579BDFu, 0LL);
    assert(botbod_life_director_is_enhanced(&d));

    int64_t t = 0LL;
    uint16_t prev_idle_act = BOTBOD_DIRECTOR_NONE;
    int64_t prev_blink_t = -1LL;
    int64_t prev_act_end_t = -100000LL;
    int64_t min_norm_blink_gap = 999999LL;
    int64_t max_norm_blink_gap = 0LL;
    int64_t double_blink_gaps = 0;
    uint32_t norm_blink_cnt = 0u;
    int64_t norm_blink_sum = 0LL;
    int64_t min_act_gap = 999999LL;
    int64_t max_act_gap = 0LL;
    uint32_t measured_act_gaps = 0u;

    /* 仿真 8000 步（约 27 分钟连续静置），充分验证克制长留白节律与多样性 */
    for (int step = 0; step < 8000; ++step) {
        t += 200LL;
        uint16_t next = botbod_life_director_on_idle_boundary(&d, t, true);
        if (next == BOTBOD_BBDV_CLIP_IDLE_BLINK) {
            bool after_act_blink = (prev_act_end_t >= 0LL) && (t - prev_act_end_t <= 1400LL);
            if (prev_blink_t >= 0LL) {
                int64_t gap = t - prev_blink_t;
                if (gap <= 600LL) {
                    double_blink_gaps++;
                } else if (!after_act_blink) {
                    if (gap < min_norm_blink_gap) min_norm_blink_gap = gap;
                    if (gap > max_norm_blink_gap) max_norm_blink_gap = gap;
                    norm_blink_sum += gap;
                    norm_blink_cnt++;
                }
            }
            t += 400LL; /* 模拟 24 帧眨眼时长 */
            botbod_life_director_on_clip_finished(&d, next, t);
            prev_blink_t = t;
        } else if (next != BOTBOD_BBDV_CLIP_IDLE) {
            /* 纯静置绝不自动触发欢呼（milestone_level_up）或摸头撒娇 */
            assert(next != BOTBOD_BBDV_CLIP_CELEBRATE);
            assert(next != BOTBOD_BBDV_CLIP_TOUCH_PET);
            /* 相邻两次破待机动作绝不连续重复 */
            assert(next != prev_idle_act);
            if (prev_act_end_t >= 0LL) {
                int64_t agap = t - prev_act_end_t;
                if (agap < min_act_gap) min_act_gap = agap;
                if (agap > max_act_gap) max_act_gap = agap;
                measured_act_gaps++;
            }
            prev_idle_act = next;
            t += 1800LL;
            botbod_life_director_on_clip_finished(&d, next, t);
            prev_act_end_t = t;
        }
    }
    assert(d.total_blinks >= 120u);
    assert(d.double_blinks >= 5u && double_blink_gaps >= 5);
    /* 双连眨占比须符合克制 ~12%（允许统计波动 5%..21%，严防回退至 24% 高频连眨） */
    uint32_t single_blinks = d.total_blinks - d.double_blinks;
    assert(d.double_blinks * 100u >= single_blinks * 5u);
    assert(d.double_blinks * 100u <= single_blinks * 21u);
    /* 疏朗自然眨眼间隔须位于 3.2~7.2s 区间（含 200ms 步长与动作抢拍余量） */
    assert(norm_blink_cnt >= 100u);
    assert(min_norm_blink_gap >= 3200LL);
    assert(max_norm_blink_gap - min_norm_blink_gap >= 2500LL);
    int64_t avg_blink_ms = norm_blink_sum / (int64_t)norm_blink_cnt;
    assert(avg_blink_ms >= 4400LL && avg_blink_ms <= 6200LL);
    /* 长留白常规破待机动作间隔须位于 22~45s 区间 */
    assert(d.idle_act_count >= 35u && measured_act_gaps >= 30u);
    assert(min_act_gap >= 22000LL);
    assert(max_act_gap >= 36000LL && max_act_gap <= 47000LL);
    assert(d.clip_play_counts[BOTBOD_BBDV_CLIP_CELEBRATE] == 0u);
    /* 4 种破待机小动作（7..10）必须全部出现 */
    for (uint16_t cid = BOTBOD_BBDV_CLIP_IDLE_WAVE; cid <= BOTBOD_BBDV_CLIP_IDLE_BOUNCE; ++cid) {
        assert(d.clip_play_counts[cid] >= 3u);
    }

    /* 2B. 刚互动后的活跃余韵期破待机间隔验证（12~22s） */
    int64_t min_fresh_gap = 999999LL, max_fresh_gap = 0LL;
    for (int trial = 0; trial < 120; ++trial) {
        botbod_life_director_t df;
        botbod_life_director_init(&df, mask16, false, (uint32_t)(trial * 97 + 19), 10000LL);
        assert(botbod_life_director_on_pet(&df, false, 11000LL, &out));
        botbod_life_director_on_clip_finished(&df, out, 12800LL);
        int64_t gap = df.next_idle_act_ms - 12800LL;
        assert(gap >= 12000LL && gap <= 22000LL);
        if (gap < min_fresh_gap) min_fresh_gap = gap;
        if (gap > max_fresh_gap) max_fresh_gap = gap;
    }
    assert(min_fresh_gap <= 14500LL && max_fresh_gap >= 19500LL);

    /* 2C. 8 剪辑变装包（如 french_mime：0..6 + 11，缺 7..10）静置绝不无故欢呼或幽灵摸头，
     * 专注慢呼吸 + 自然眨眼；主动摸头与 4 连摸彩蛋照常触发 */
    uint32_t mask8_outfit = 0x7Fu | (1u << BOTBOD_BBDV_CLIP_TOUCH_PET);
    botbod_life_director_t d8;
    botbod_life_director_init(&d8, mask8_outfit, false, 0xCAFEBABEu, 0LL);
    assert(botbod_life_director_is_enhanced(&d8));
    int64_t t8 = 0LL;
    for (int step = 0; step < 2000; ++step) {
        t8 += 200LL;
        uint16_t n8 = botbod_life_director_on_idle_boundary(&d8, t8, true);
        assert(n8 == BOTBOD_BBDV_CLIP_IDLE || n8 == BOTBOD_BBDV_CLIP_IDLE_BLINK);
        if (n8 == BOTBOD_BBDV_CLIP_IDLE_BLINK) {
            t8 += 350LL;
            botbod_life_director_on_clip_finished(&d8, n8, t8);
        }
    }
    assert(d8.total_blinks >= 40u);
    assert(d8.idle_act_count == 0u);
    assert(d8.clip_play_counts[BOTBOD_BBDV_CLIP_CELEBRATE] == 0u);
    /* 8 剪辑变装包摸头 1~3 次触发撒娇，4 连摸照常触发欢呼彩蛋，互动完退回静置仍不无故欢呼 */
    assert(botbod_life_director_on_pet(&d8, false, t8 + 100LL, &out) &&
           out == BOTBOD_BBDV_CLIP_TOUCH_PET);
    assert(botbod_life_director_on_pet(&d8, true, t8 + 700LL, &out) &&
           out == BOTBOD_BBDV_CLIP_TOUCH_PET);
    assert(botbod_life_director_on_pet(&d8, false, t8 + 1300LL, &out) &&
           out == BOTBOD_BBDV_CLIP_TOUCH_PET);
    assert(botbod_life_director_on_pet(&d8, false, t8 + 1900LL, &out) &&
           out == BOTBOD_BBDV_CLIP_CELEBRATE);
    botbod_life_director_on_clip_finished(&d8, out, t8 + 3700LL);
    int64_t t8_after = t8 + 3700LL;
    for (int step = 0; step < 400; ++step) {
        t8_after += 200LL;
        uint16_t n8 = botbod_life_director_on_idle_boundary(&d8, t8_after, true);
        assert(n8 == BOTBOD_BBDV_CLIP_IDLE || n8 == BOTBOD_BBDV_CLIP_IDLE_BLINK);
        if (n8 == BOTBOD_BBDV_CLIP_IDLE_BLINK) {
            t8_after += 350LL;
            botbod_life_director_on_clip_finished(&d8, n8, t8_after);
        }
    }
    assert(d8.idle_act_count == 0u);
    assert(d8.clip_play_counts[BOTBOD_BBDV_CLIP_CELEBRATE] == 1u); /* 仅 4 连摸彩蛋那 1 次 */

    /* 3. 空闲时长动态权重验证：长空闲（>60s）伸懒腰(9)出现率显著高于刚活跃期（<15s） */
    uint32_t stretch_short = 0u, stretch_long = 0u;
    for (int trial = 0; trial < 400; ++trial) {
        botbod_life_director_t ds, dl;
        botbod_life_director_init(&ds, mask16, false, (uint32_t)(trial + 11), 0LL);
        ds.next_blink_ms = 9999999LL;
        ds.next_idle_act_ms = 5000LL;
        uint16_t picked_s = botbod_life_director_on_idle_boundary(&ds, 6000LL, true);
        if (picked_s == BOTBOD_BBDV_CLIP_IDLE_STRETCH) {
            stretch_short++;
        }
        botbod_life_director_init(&dl, mask16, false, (uint32_t)(trial + 11), 0LL);
        dl.next_blink_ms = 9999999LL;
        dl.next_idle_act_ms = 90000LL;
        uint16_t picked_l = botbod_life_director_on_idle_boundary(&dl, 91000LL, true);
        if (picked_l == BOTBOD_BBDV_CLIP_IDLE_STRETCH) {
            stretch_long++;
        }
    }
    assert(stretch_long > stretch_short * 2u);

    /* 4. 物理互动优先级仲裁：轻揉脸、4 连拍彩蛋、惊觉冷却、翻转眩晕覆盖惊觉、审批清空一切 */
    botbod_life_director_t p;
    botbod_life_director_init(&p, mask16, false, 42u, 10000LL);
    assert(botbod_life_director_on_pet(&p, true, 10500LL, &out)
           && out == BOTBOD_BBDV_CLIP_TOUCH_PET);
    assert(botbod_life_director_on_pet(&p, false, 11000LL, &out));
    assert(botbod_life_director_on_pet(&p, false, 11500LL, &out));
    assert(botbod_life_director_on_pet(&p, false, 12000LL, &out)
           && out == BOTBOD_BBDV_CLIP_CELEBRATE);
    /* 惊觉可打断轻摸，且冷却内不重复触发；翻转眩晕优先级高于惊觉 */
    assert(botbod_life_director_on_startle(&p, BOTBOD_STARTLE_SOUND, 12500LL, &out) &&
           out == BOTBOD_BBDV_CLIP_ALERT_STARTLE);
    assert(!botbod_life_director_on_startle(&p, BOTBOD_STARTLE_SHAKE, 13000LL, &out));
    assert(botbod_life_director_on_flip(&p, 13100LL, &out) && out == BOTBOD_BBDV_CLIP_FLIP_DIZZY);
    /* 翻转眩晕中不能被普通轻摸抢断 */
    assert(!botbod_life_director_on_pet(&p, true, 13200LL, &out));
    /* 高危审批强制清掉一切覆盖 */
    botbod_life_director_on_base_state(&p, BOTBOD_BBDV_CLIP_APPROVAL, 13300LL);
    assert(botbod_life_director_peek_override(&p) == BOTBOD_DIRECTOR_NONE);
    assert(!botbod_life_director_on_flip(&p, 13400LL, &out));

    /* 5. 工作态持续自动无痕插播多变子动作（喝咖啡 14 & 思索 15）与优雅收势保护 */
    botbod_life_director_on_base_state(&p, BOTBOD_BBDV_CLIP_WORKING, 20000LL);
    uint32_t coffee_n = 0u, ponder_n = 0u;
    uint32_t work_same_cnt = 0u, work_total_sub = 0u;
    uint16_t prev_work_sub = BOTBOD_DIRECTOR_NONE;
    int64_t wt = 20000LL;
    for (int loop = 0; loop < 120; ++loop) {
        wt += 1800LL;
        uint16_t wn = botbod_life_director_on_working_loop_end(&p, wt, true);
        if (wn != BOTBOD_BBDV_CLIP_WORKING) {
            assert(botbod_life_director_override_is_work_sub(&p));
            if (prev_work_sub != BOTBOD_DIRECTOR_NONE && wn == prev_work_sub) {
                work_same_cnt++;
            }
            prev_work_sub = wn;
            work_total_sub++;
            if (wn == BOTBOD_BBDV_CLIP_WORK_COFFEE) coffee_n++;
            if (wn == BOTBOD_BBDV_CLIP_WORK_PONDER) ponder_n++;
            wt += 1800LL;
            botbod_life_director_on_clip_finished(&p, wn, wt);
            assert(!botbod_life_director_override_is_work_sub(&p));
        }
    }
    assert(coffee_n >= 6u && ponder_n >= 6u);
    assert(work_same_cnt * 3u < work_total_sub); /* 工作子动作优先交替变化，避免高频连喝咖啡 */

    /* 5B. 工作子动作播到一半切回 IDLE 不得提前斩断 override_from_working（经 Outro 收势）；
     * 但切往 SPEAKING / APPROVAL 必须立刻清空覆盖抢占响应 */
    botbod_life_director_t wg;
    botbod_life_director_init(&wg, mask16, false, 77u, 1000LL);
    botbod_life_director_on_base_state(&wg, BOTBOD_BBDV_CLIP_WORKING, 1100LL);
    uint16_t spawned_sub = BOTBOD_BBDV_CLIP_WORKING;
    for (int k = 0; k < 10 && spawned_sub == BOTBOD_BBDV_CLIP_WORKING; ++k) {
        spawned_sub = botbod_life_director_on_working_loop_end(&wg, 1200LL + k * 1800LL, true);
    }
    assert(spawned_sub == BOTBOD_BBDV_CLIP_WORK_COFFEE ||
           spawned_sub == BOTBOD_BBDV_CLIP_WORK_PONDER);
    assert(botbod_life_director_override_is_work_sub(&wg));
    botbod_life_director_on_base_state(&wg, BOTBOD_BBDV_CLIP_IDLE, 12000LL);
    assert(botbod_life_director_peek_override(&wg) == spawned_sub);
    assert(botbod_life_director_override_is_work_sub(&wg));
    botbod_life_director_on_base_state(&wg, BOTBOD_BBDV_CLIP_SPEAKING, 12100LL);
    assert(botbod_life_director_peek_override(&wg) == BOTBOD_DIRECTOR_NONE);
    assert(botbod_life_director_force_clip(&wg, BOTBOD_BBDV_CLIP_WORK_COFFEE, 12200LL));
    botbod_life_director_on_base_state(&wg, BOTBOD_BBDV_CLIP_APPROVAL, 12300LL);
    assert(botbod_life_director_peek_override(&wg) == BOTBOD_DIRECTOR_NONE);

    /* 5C. 连续轻揉脸颊变化度验证：首次固定亲昵撒娇，连续揉脸有动态变奏且 4 连揉触发大欢呼 */
    botbod_life_director_t rub_d;
    botbod_life_director_init(&rub_d, mask16, false, 999u, 5000LL);
    uint32_t rub_varied = 0u;
    for (int r = 0; r < 12; ++r) {
        int64_t base_t = 10000LL + (int64_t)r * 10000LL;
        uint16_t c1 = 0, c2 = 0, c3 = 0, c4 = 0;
        assert(botbod_life_director_on_pet(&rub_d, true, base_t, &c1) &&
               c1 == BOTBOD_BBDV_CLIP_TOUCH_PET);
        assert(botbod_life_director_on_pet(&rub_d, true, base_t + 600LL, &c2) && c2 != c1);
        assert(botbod_life_director_on_pet(&rub_d, true, base_t + 1200LL, &c3) && c3 != c2);
        assert(botbod_life_director_on_pet(&rub_d, true, base_t + 1800LL, &c4) &&
               c4 == BOTBOD_BBDV_CLIP_CELEBRATE);
        if (c2 != BOTBOD_BBDV_CLIP_TOUCH_PET || c3 != BOTBOD_BBDV_CLIP_TOUCH_PET) {
            rub_varied++;
        }
    }
    assert(rub_varied >= 4u);

    /* 5D. 主动语音交互（唤醒/工作/发言）须立即抢占清除摸头与惊觉覆盖，同时保留调试点播与翻转眩晕 */
    botbod_life_director_t vp;
    botbod_life_director_init(&vp, mask16, false, 314u, 20000LL);
    assert(botbod_life_director_on_pet(&vp, false, 20500LL, &out));
    assert(botbod_life_director_peek_override(&vp) != BOTBOD_DIRECTOR_NONE);
    botbod_life_director_on_base_state(&vp, BOTBOD_BBDV_CLIP_WAKING, 20600LL);
    assert(botbod_life_director_peek_override(&vp) == BOTBOD_DIRECTOR_NONE);
    botbod_life_director_on_base_state(&vp, BOTBOD_BBDV_CLIP_IDLE, 21000LL);
    assert(botbod_life_director_on_startle(&vp, BOTBOD_STARTLE_SHAKE, 26000LL, &out));
    assert(botbod_life_director_peek_override(&vp) == BOTBOD_BBDV_CLIP_ALERT_STARTLE);
    botbod_life_director_on_base_state(&vp, BOTBOD_BBDV_CLIP_WORKING, 26100LL);
    assert(botbod_life_director_peek_override(&vp) == BOTBOD_DIRECTOR_NONE);
    /* 手动点播仍不被语音态误清 */
    assert(botbod_life_director_force_clip(&vp, BOTBOD_BBDV_CLIP_IDLE_WAVE, 26200LL));
    botbod_life_director_on_base_state(&vp, BOTBOD_BBDV_CLIP_SPEAKING, 26300LL);
    assert(botbod_life_director_peek_override(&vp) == BOTBOD_BBDV_CLIP_IDLE_WAVE);

    /* 6. 空指针与越界点播防御 */
    botbod_life_director_init(NULL, 0u, false, 0u, 0LL);
    assert(!botbod_life_director_force_clip(&p, 24u, wt));
    assert(!botbod_life_director_force_clip(&p, 16u, wt));
    assert(botbod_life_director_force_clip(&p, BOTBOD_BBDV_CLIP_WORK_COFFEE, wt));
    assert(botbod_life_director_override_is_work_sub(&p));

    /* 7. 默认待机「清晰实体呼吸 + 枢纽静息留白」步进调度器（botbod_idle_pacer）全规格与边界回归：
     * 覆盖 65/97 帧无缝、60 帧普通循环、210 帧长素材、30fps 包与空指针防御 */
    const uint32_t cases_fc[3] = {65u, 97u, 60u};
    const bool cases_sl[3] = {true, true, false};
    const uint32_t cases_steps[3] = {64u, 96u, 60u};
    for (int ci = 0; ci < 3; ++ci) {
        botbod_idle_pacer_t pc;
        botbod_idle_pacer_init(&pc, cases_fc[ci], cases_sl[ci], 60u);
        assert(pc.active);
        assert(pc.cycle_steps == cases_steps[ci]);
        assert(pc.target_cycle_ticks == 216u);
        assert(pc.hold_ticks == 216u - cases_steps[ci]);
        assert(pc.cycle_ms >= 3400u && pc.cycle_ms <= 3800u);
        assert(pc.hold_ms >= 1900u && pc.hold_ms <= 2700u);
        assert(botbod_idle_pacer_in_hub_hold(&pc));
        assert(!botbod_idle_pacer_in_mid_blend(&pc));
        assert(botbod_idle_pacer_current_w32(&pc) == 32u);

        /* 复位进入完整一圈并连续跑 3 完整圈：每圈精准留白 + 实体呼吸 = 216 拍，
         * 全程纯净单槽 w=32 零重影 */
        botbod_idle_pacer_reset_cycle(&pc);
        for (int cyc = 0; cyc < 3; ++cyc) {
            uint32_t hold_cnt = 0u;
            uint32_t breath_cnt = 0u;
            for (uint32_t tk = 0u; tk < 216u; ++tk) {
                uint8_t w = 0u;
                bool adv = botbod_idle_pacer_next_tick(&pc, &w);
                assert(w == 32u);
                assert(botbod_idle_pacer_current_w32(&pc) == 32u);
                assert(!botbod_idle_pacer_in_mid_blend(&pc));
                if (!adv) {
                    assert(botbod_idle_pacer_in_hub_hold(&pc));
                    hold_cnt++;
                } else {
                    assert(!botbod_idle_pacer_in_hub_hold(&pc));
                    breath_cnt++;
                }
            }
            assert(hold_cnt == pc.hold_ticks);
            assert(breath_cnt == cases_steps[ci]);
            botbod_idle_pacer_enter_hub_hold(&pc);
            assert(botbod_idle_pacer_in_hub_hold(&pc));
        }
    }

    /* 原生已 >= 3.4s 的长待机素材（210 帧无缝循环 @ 60fps = 3.48s）自动原速直出不做额外留白 */
    botbod_idle_pacer_t pc_long;
    botbod_idle_pacer_init(&pc_long, 210u, true, 60u);
    assert(!pc_long.active && pc_long.hold_ticks == 0u);
    uint8_t w_long = 0u;
    assert(botbod_idle_pacer_next_tick(&pc_long, &w_long) && w_long == 32u);
    assert(!botbod_idle_pacer_in_hub_hold(&pc_long));
    assert(!botbod_idle_pacer_in_mid_blend(&pc_long));

    /* 30 FPS 老包（45 帧普通循环 = 1.5s）在 3.60s 周期内分配 63 拍留白 + 45 拍原速起伏 = 108 拍 */
    botbod_idle_pacer_t pc30;
    botbod_idle_pacer_init(&pc30, 45u, false, 30u);
    botbod_idle_pacer_reset_cycle(&pc30);
    assert(pc30.active && pc30.target_cycle_ticks == 108u &&
           pc30.hold_ticks == 63u && pc30.cycle_ms == 3600u);
    uint32_t adv30 = 0u;
    for (uint32_t tk = 0u; tk < 108u; ++tk) {
        uint8_t w30 = 0u;
        if (botbod_idle_pacer_next_tick(&pc30, &w30)) {
            adv30++;
        }
        assert(w30 == 32u);
    }
    assert(adv30 == 45u && !botbod_idle_pacer_in_mid_blend(&pc30));

    /* 同步回退路径原速步进与空指针/零帧边界防御 */
    assert(botbod_idle_pacer_step_interval_ms(65u, true, 60u) == 16u);
    assert(botbod_idle_pacer_step_interval_ms(97u, true, 60u) == 16u);
    assert(botbod_idle_pacer_step_interval_ms(45u, false, 30u) == 33u);
    botbod_idle_pacer_init(NULL, 65u, true, 60u);
    botbod_idle_pacer_reset_cycle(NULL);
    botbod_idle_pacer_enter_hub_hold(NULL);
    uint8_t w_null = 0u;
    assert(botbod_idle_pacer_next_tick(NULL, &w_null) && w_null == 32u);
    assert(!botbod_idle_pacer_in_hub_hold(NULL));
    assert(!botbod_idle_pacer_in_mid_blend(NULL));
    assert(botbod_idle_pacer_current_w32(NULL) == 32u);
    botbod_idle_pacer_t pc_zero;
    botbod_idle_pacer_init(&pc_zero, 0u, true, 0u);
    assert(!pc_zero.active && botbod_idle_pacer_next_tick(&pc_zero, &w_null) && w_null == 32u);

    /* 8. 语境反应导演（botbod_life_director_on_speech_cue）：
     * 16 剪辑全命中 + 8 剪辑法式默剧装优雅降级 */
    assert(botbod_life_director_parse_emotion("Happy") == BOTBOD_EMO_HAPPY);
    assert(botbod_life_director_parse_emotion("urgent") == BOTBOD_EMO_ALERT);
    assert(botbod_life_director_parse_gesture("Celebrate") == BOTBOD_GEST_CELEBRATE);
    assert(botbod_life_director_parse_pace("lively") == BOTBOD_PACE_LIVELY);

    botbod_life_director_t dc16;
    botbod_life_director_init(&dc16, mask16, false, 1234u, 1000LL);
    assert(!botbod_life_director_on_speech_cue(&dc16, BOTBOD_EMO_NEUTRAL, BOTBOD_GEST_NONE,
                                               BOTBOD_PACE_CALM, 2000LL, &out));
    assert(botbod_life_director_on_speech_cue(&dc16, BOTBOD_EMO_HAPPY, BOTBOD_GEST_NONE,
                                              BOTBOD_PACE_LIVELY, 2600LL, &out) &&
           out == BOTBOD_BBDV_CLIP_IDLE_WAVE);
    assert(botbod_life_director_override_is_speech_cue(&dc16));
    /* 进入 SPEAKING 态必须保留刚排入的语境起手覆盖，不能被立刻抹掉 */
    botbod_life_director_on_base_state(&dc16, BOTBOD_BBDV_CLIP_SPEAKING, 2650LL);
    assert(botbod_life_director_peek_override(&dc16) == BOTBOD_BBDV_CLIP_IDLE_WAVE);
    /* 400ms 防抖期内不重复覆盖 */
    assert(!botbod_life_director_on_speech_cue(&dc16, BOTBOD_EMO_EXCITED, BOTBOD_GEST_CELEBRATE,
                                               BOTBOD_PACE_LIVELY, 2800LL, &out));
    /* 播完 1 圈收尾复位 */
    botbod_life_director_on_clip_finished(&dc16, BOTBOD_BBDV_CLIP_IDLE_WAVE, 3600LL);
    assert(!botbod_life_director_override_is_speech_cue(&dc16));
    assert(botbod_life_director_peek_override(&dc16) == BOTBOD_DIRECTOR_NONE);
    /* 用户主动抢话 WAKING 必须立即清掉语境覆盖 */
    assert(botbod_life_director_on_speech_cue(&dc16, BOTBOD_EMO_CURIOUS, BOTBOD_GEST_NONE,
                                              BOTBOD_PACE_NORMAL, 4500LL, &out) &&
           out == BOTBOD_BBDV_CLIP_IDLE_CURIOUS);
    botbod_life_director_on_base_state(&dc16, BOTBOD_BBDV_CLIP_WAKING, 4550LL);
    assert(botbod_life_director_peek_override(&dc16) == BOTBOD_DIRECTOR_NONE);

    /* 8 剪辑法式默剧装降级：
     * happy->touch_pet(11), excited->celebrate(5), alert->waking(1), thinking->working(2) */
    botbod_life_director_t dc8;
    botbod_life_director_init(&dc8, mask8_outfit, false, 5678u, 1000LL);
    assert(botbod_life_director_on_speech_cue(&dc8, BOTBOD_EMO_HAPPY, BOTBOD_GEST_NONE,
                                              BOTBOD_PACE_LIVELY, 2000LL, &out) &&
           out == BOTBOD_BBDV_CLIP_TOUCH_PET);
    botbod_life_director_on_clip_finished(&dc8, out, 3000LL);
    assert(botbod_life_director_on_speech_cue(&dc8, BOTBOD_EMO_EXCITED, BOTBOD_GEST_NONE,
                                              BOTBOD_PACE_LIVELY, 3500LL, &out) &&
           out == BOTBOD_BBDV_CLIP_CELEBRATE);
    botbod_life_director_on_clip_finished(&dc8, out, 4500LL);
    assert(botbod_life_director_on_speech_cue(&dc8, BOTBOD_EMO_ALERT, BOTBOD_GEST_NONE,
                                              BOTBOD_PACE_NORMAL, 5000LL, &out) &&
           out == BOTBOD_BBDV_CLIP_WAKING);
    botbod_life_director_on_clip_finished(&dc8, out, 6000LL);
    assert(botbod_life_director_on_speech_cue(&dc8, BOTBOD_EMO_THINKING, BOTBOD_GEST_NONE,
                                              BOTBOD_PACE_CALM, 6500LL, &out) &&
           out == BOTBOD_BBDV_CLIP_WORKING);

    /* 9. 说话态声画包络同步节拍器（botbod_speak_pacer）：从容降速、静音停稳枢纽帧、轻韵律限幅 */
    botbod_speak_pacer_t sp;
    botbod_speak_pacer_init(&sp, BOTBOD_PACE_CALM);
    /* 未开播静音在枢纽帧稳停不推进 */
    for (int i = 0; i < 30; ++i) {
        assert(!botbod_speak_pacer_next_tick(&sp, 17u, 0.0f, false, true));
        assert(botbod_speak_pacer_get_voice_offset_q8(&sp) == 0);
    }
    /* 有声播报 2 秒（120 拍 @ 17ms）：CALM 档位应推进约 48~68 帧（告别 120 帧 60 FPS 狂抽） */
    uint32_t calm_steps = 0u;
    int max_off_abs = 0;
    for (int i = 0; i < 120; ++i) {
        if (botbod_speak_pacer_next_tick(&sp, 17u, 0.45f, true, false)) {
            calm_steps++;
        }
        int oy = botbod_speak_pacer_get_voice_offset_q8(&sp);
        int ao = (oy < 0) ? -oy : oy;
        if (ao > max_off_abs) max_off_abs = ao;
    }
    assert(calm_steps >= 42u && calm_steps <= 72u);
    assert(max_off_abs > 20 && max_off_abs <= 384);
    /* 句间换气静音超过 180ms：回到枢纽帧后必须停稳 */
    for (int i = 0; i < 20; ++i) {
        (void)botbod_speak_pacer_next_tick(&sp, 17u, 0.01f, true, true);
    }
    assert(!botbod_speak_pacer_next_tick(&sp, 17u, 0.01f, true, true));
    assert(sp.holding_at_hub);
    /* 一圈结束插入短呼吸停顿 */
    botbod_speak_pacer_set_pace(&sp, BOTBOD_PACE_LIVELY);
    botbod_speak_pacer_on_loop_end(&sp);
    assert(sp.loop_pause_ms > 0u);
    assert(!botbod_speak_pacer_next_tick(&sp, 17u, 0.25f, true, true));

    printf("PASS: life director C11 tests (blinks=%u dbl=%u avg_blink=%lldms acts=%u "
           "act_gap=[%lld,%lld]ms coffee=%u ponder=%u st_s=%u st_l=%u)\n",
           (unsigned)d.total_blinks, (unsigned)d.double_blinks, (long long)avg_blink_ms,
           (unsigned)d.idle_act_count, (long long)min_act_gap, (long long)max_act_gap,
           (unsigned)coffee_n, (unsigned)ponder_n, (unsigned)stretch_short, (unsigned)stretch_long);
    return 0;
}
""",
        encoding="utf-8",
    )
    exe = tmp_path / "test_life_director"
    subprocess.run(
        [
            "cc",
            "-std=c11",
            "-Wall",
            "-Wextra",
            "-Werror",
            "-fsanitize=address,undefined",
            "-fno-omit-frame-pointer",
            f"-I{ESP32_DIR / 'components' / 'botbod_bbhd' / 'include'}",
            str(harness_c),
            str(ESP32_DIR / "components" / "botbod_bbhd" / "src" / "botbod_life_director.c"),
            "-o",
            str(exe),
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    proc = subprocess.run([str(exe)], check=True, capture_output=True, text=True)
    assert "PASS: life director C11 tests" in proc.stdout


def test_botbod_zh_font_gb2312_and_list_alignment_regression() -> None:
    """核验 4-bpp 压缩中文字库覆盖全量 GB2312 一级汉字、28 px 兜底及列表偶对称。"""
    import re

    sdk = (ESP32_DIR / "sdkconfig.defaults").read_text(encoding="utf-8")
    assert "CONFIG_LV_USE_FONT_COMPRESSED=y" in sdk, "必须开启 LVGL 9 压缩字体支持以容纳全量中文"

    lv_conf = (ESP32_DIR / "tests" / "ui_sim" / "lv_conf.h").read_text(encoding="utf-8")
    assert re.search(r"#define\s+LV_USE_FONT_COMPRESSED\s+1\b", lv_conf), (
        "主机仿真 lv_conf.h 必须与固件一致开启 LV_USE_FONT_COMPRESSED=1"
    )

    font_src = (ESP32_DIR / "main" / "botbod_font_zh.c").read_text(encoding="utf-8")
    assert ".fallback = &botbod_font_zh_22" in font_src, "28 px 标题字库必须配置 22 px 回退防缺字"

    # 构造国标 GB2312 一级常用汉字（16~55 区，共 3,755 字）+ 现代高频日常词
    gb2312_l1: set[int] = set()
    for q in range(16, 56):
        w_end = 89 if q == 55 else 94
        for w in range(1, w_end + 1):
            ch = bytes([0xA0 + q, 0xA0 + w]).decode("gb2312")
            gb2312_l1.add(ord(ch))
    assert len(gb2312_l1) == 3755

    extra_required = set(
        ord(c) for c in "北京上海深圳广州雨伞云咖啡高铁℃…，。！？；：、（）【】《》“”‘’·"
    )
    required_cps = gb2312_l1 | extra_required

    for size in (16, 18, 22):
        dsc_m = re.search(rf"botbod_font_zh_{size}_dsc\s*=\s*\{{(.*?)\}};", font_src, re.S)
        assert dsc_m is not None, f"缺少 {size}px 字体描述符"
        assert ".bpp = 4" in dsc_m.group(1), f"{size}px 字库须为 4-bpp 抗锯齿格式"
        assert "LV_FONT_FMT_TXT_COMPRESSED" in dsc_m.group(1), (
            f"{size}px 字库须启用 LVGL 9 原生压缩以严守 4 MB App 分区余量"
        )

        cm_m = re.search(rf"botbod_font_zh_{size}_cmaps\[\]\s*=\s*\{{(.*?)\}};", font_src, re.S)
        assert cm_m is not None, f"缺少 {size}px cmap 表"
        covered: set[int] = set()
        for blk in re.findall(r"\{(.*?)\}", cm_m.group(1), re.S):
            rs = int(re.search(r"\.range_start\s*=\s*(\w+)", blk).group(1), 0)
            rl = int(re.search(r"\.range_length\s*=\s*(\w+)", blk).group(1), 0)
            ul = re.search(r"\.unicode_list\s*=\s*(\w+)", blk).group(1)
            if ul == "NULL":
                covered.update(range(rs, rs + rl))
            else:
                lm = re.search(rf"{ul}\[\]\s*=\s*\{{(.*?)\}};", font_src, re.S)
                assert lm is not None
                for off_tok in re.findall(r"0x[0-9a-fA-F]+|\d+", lm.group(1)):
                    covered.add(rs + int(off_tok, 0))
        missing = required_cps - covered
        assert not missing, f"{size}px 中文字库缺失 {len(missing)} 个必收字符，如: " + "".join(
            chr(c) for c in sorted(missing)[:16]
        )

    # 校验列表合成器宽度与偶对称对齐（消除 s_comp_list_x0=81 与 dst_x0&~1=80 1 像素左右跳动）
    menu_src = (ESP32_DIR / "main" / "botbod_ui_menu.c").read_text(encoding="utf-8")
    assert "static int32_t s_comp_list_w = 306;" in menu_src
    assert "static int32_t s_comp_list_x0 = 80;" in menu_src
    assert "(((int32_t)w - s_comp_list_w) / 2) & ~1" in menu_src
    assert "ui_sanitize_display_text(" in menu_src
    assert "LV_SYMBOL_" not in menu_src, "界面标签禁止残留无字形 LV_SYMBOL 宏"

    net_src = (ESP32_DIR / "main" / "botbod_net_bbp.c").read_text(encoding="utf-8")
    assert "botbod_utf8_copy(" in net_src and "botbod_utf8_trim_tail_inplace(" in net_src

    ui_core_src = (ESP32_DIR / "components" / "botbod_core" / "src" / "botbod_ui_core.c").read_text(
        encoding="utf-8"
    )
    assert "size_t botbod_utf8_copy(" in ui_core_src
    assert "size_t botbod_utf8_trim_tail_inplace(" in ui_core_src


def test_smooth_transitions_and_xfade_architecture() -> None:
    """星形枢纽零虚影实体快收、清晰留白呼吸、极短兜底叠化与跨核并发防线回归检查。"""
    import re

    avatar_src = (ESP32_DIR / "main" / "botbod_bbhd_jpeg.c").read_text(encoding="utf-8")
    m_frames = re.search(r"#define\s+BOTBOD_XFADE_FRAMES\s+(\d+)u?", avatar_src)
    assert m_frames is not None, "缺少双槽硬件叠化帧数定义"
    xfade_frames = int(m_frames.group(1))
    assert 4 <= xfade_frames <= 8, (
        f"兜底双槽硬件叠化帧数须收紧至 4~8 帧防长重影虚影，实测 {xfade_frames}"
    )
    assert "bbdv_is_star_hub_pack(" in avatar_src, "必须自动识别星形枢纽包走零虚影实体衔接"
    assert "bbdv_clip_is_idle_hub_aligned(" in avatar_src, "主干枢纽剪辑须全量免叠化零虚影直切"
    assert "s_bbdv_hub_return_active" in avatar_src, (
        "中段常规切态须经实体枢纽收势回 F_0 而非半透明鬼影叠化"
    )
    assert "s_bbdv_prefetch_skip_fidx" in avatar_src, (
        "MMU 零拷贝区实体快收须支持 2x 步进并在末 8 帧缓停落地"
    )
    assert "merge_avatar_rect(out_rect, &r_skip)" in avatar_src, (
        "2x 实体快收须合并两帧脏区包围盒防局部残影"
    )
    assert "bbdv_decode_idle_interp_slot(" not in avatar_src, (
        "禁止对高对比度待机剪辑做双槽帧间半透明像素混合，杜绝黑白条纹重影"
    )
    assert "botbod_idle_pacer_enter_hub_hold(" in avatar_src, (
        "默认待机须采用清晰实体呼吸 + F_0 枢纽静息留白模式"
    )
    assert "resume_xfade_kf" in avatar_src, "必须保留叠化中途关键帧重同步上下文防 1 帧硬跳"
    assert "bbdv_bake_xfade_into_old_slot" in avatar_src, (
        "叠化中途被打断必须原地烘焙真实混合帧入旧槽，彻底消除 1 帧闪回倒跳"
    )
    assert "((pf_xfade_old_slot >= 0 && pf_xfade_w32 < 32u) || (pf_off_y_q8 == 0))" in avatar_src, (
        "Core 0 use_fence 必须与 Core 1 beam_chase 对齐，消除双槽叠化单缓冲跨核写穿竞态"
    )
    assert "uint8_t dec_slot =" in avatar_src, "阶段 2B 解码须避开冻结旧槽防止双槽混色污染"
    assert "botbod_idle_pacer_next_tick(" in avatar_src, "默认待机必须启用枢纽留白步进调度器"
    assert "if (spins >= 220000u)" in avatar_src, (
        "display_flash_yield_hook 须统一延展护航至尾条落袋，"
        "杜绝非叠化禁窗帧 2.4ms 强闯冻结 Flash Cache"
    )
    assert "atomic_store_explicit(&s_disp_reading_buf[acquired_blend_idx], true" in avatar_src, (
        "acquire_latest_frame_blend_q8 交出双槽帧后须在唤醒 Core 0 前立即登记读占用，封死写穿竞态"
    )
    assert (
        "if (s_pending_outfit_xfade && s_worker_bufs[0] != NULL && s_worker_bufs[1] != NULL)"
        in avatar_src
    ), "换装热重载首帧须直接触发双槽叠化，严禁受 can_xfade 阻断导致 1 帧硬闪穿帮"
    # 验证 !is_kf && !seq_ok 路径绝不暴力清零 s_xfade_active
    m_seq_guard = re.search(r"if\s*\(!is_kf\s*&&\s*!seq_ok\)\s*\{(.*?)\}", avatar_src, re.S)
    assert m_seq_guard is not None
    assert "s_xfade_active = false" not in m_seq_guard.group(1), (
        "非关键帧失序分支禁止暴力清空 s_xfade_active 导致 1 帧硬跳"
    )

    disp_hdr = (ESP32_DIR / "main" / "botbod_disp.h").read_text(encoding="utf-8")
    disp_src = (ESP32_DIR / "main" / "botbod_disp.c").read_text(encoding="utf-8")
    assert "void botbod_disp_set_home_sub_opa(uint8_t opa);" in disp_hdr
    assert "void botbod_disp_set_home_reply_chrome_opa(uint8_t opa);" in disp_hdr
    assert "botbod_disp_present_bg_pill(" in disp_hdr and "botbod_disp_present_bg_pill(" in disp_src
    assert (
        "botbod_disp_present_modal_ex(" in disp_hdr and "botbod_disp_present_modal_ex(" in disp_src
    )
    assert (
        "botbod_disp_present_transition(" in disp_hdr
        and "botbod_disp_present_transition(" in disp_src
    )
    assert "if (!has_xfade && s_fctx.dma_inflight && y1 < req_y1)" in disp_src, (
        "双槽叠化帧期间必须禁开条带间隙 Flash 窗以压平 expr 撕裂"
    )
    assert "if (!wardrobe_active && !tap_fx_active)" in disp_src, (
        "点击星芒叠层期间须禁开条带间隙 Flash 窗，防止非 MMU 分块读盘与星芒撞车引发撕裂"
    )
    assert "void botbod_disp_set_home_sub_opa(uint8_t opa)" in disp_src
    assert "void botbod_disp_set_home_reply_chrome_opa(uint8_t opa)" in disp_src

    menu_src = (ESP32_DIR / "main" / "botbod_ui_menu.c").read_text(encoding="utf-8")
    for token in (
        "step_home_compose_anim_locked",
        "set_home_shift_target_locked",
        "animate_modal_pop_out",
        "overlay_close_done_cb",
        "settings_subpage_exit_done_cb",
        "open_overlay_view_ex_locked",
        "close_overlay_view_ex_locked",
        "set_settings_subpage_ex_locked",
        "start_hw_transition_locked",
        "botbod_disp_present_transition",
        "botbod_disp_present_modal_ex",
        "botbod_disp_present_bg_pill",
        "clear_reply_card_keep_shift_locked",
    ):
        assert token in menu_src, f"botbod_ui_menu.c 缺少平滑过渡核心符号：{token}"


def test_wardrobe_c_engine_asan_ubsan_and_safety_redlines(tmp_path: Path) -> None:
    """ASan/UBSan 编译真机新版 botbod_wardrobe.c：验贴纸移除、分区红线、SHA-256 与变身粒子。"""
    assets_h = ESP32_DIR / "main" / "botbod_wardrobe_assets.h"
    wardrobe_c = ESP32_DIR / "main" / "botbod_wardrobe.c"
    assert not assets_h.exists(), "废弃的 2D 贴纸位图头文件必须彻底移除以收回 App 空间"
    assert wardrobe_c.is_file()

    harness_c = tmp_path / "test_wardrobe_host.c"
    harness_c.write_text(
        r"""
#include "botbod_wardrobe.h"
#include "botbod_app_shared.h"
#include <assert.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

static size_t count_nonzero(const uint16_t *fb, size_t n) {
    size_t c = 0;
    for (size_t i = 0; i < n; ++i) {
        if (fb[i] != 0u) ++c;
    }
    return c;
}

int main(void) {
    /* 1. 初始化与默认全身套装目录 */
    botbod_wardrobe_init();
    botbod_wardrobe_state_t st;
    botbod_wardrobe_get_state(&st);
    assert(strcmp(st.outfit_id, "default") == 0);
    assert(botbod_wardrobe_get_catalog_count() == 4u);
    assert(!botbod_wardrobe_is_animating());

    /* 2. 安全红线：仅允许写入 bb_media @ 0xC20000 <= 19 MiB，严禁触碰 NVS / 引导 / App */
    assert(botbod_wardrobe_validate_media_partition("bb_media", 0xC20000u, 19u * 1024u * 1024u));
    assert(!botbod_wardrobe_validate_media_partition("nvs", 0x11000u, 0xC000u));
    assert(!botbod_wardrobe_validate_media_partition("ota_0", 0x20000u, 4u * 1024u * 1024u));
    assert(!botbod_wardrobe_validate_media_partition("bb_media", 0x11000u, 4096u));
    assert(!botbod_wardrobe_validate_media_partition("bb_media", 0xC20000u, 20u * 1024u * 1024u));

    /* 3. 无线安装请求严格校验 */
    botbod_outfit_install_req_t req;
    memset(&req, 0, sizeof(req));
    char err[96] = {0};
    strcpy(req.outfit_id, "french_mime");
    strcpy(req.outfit_name, "法式默剧装");
    strcpy(req.url, "http://192.168.1.10:8080/v1/wardrobe/outfits/french_mime/stream?tok=abc");
    strcpy(req.sha256_hex, "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad");
    req.size_bytes = 7u * 1024u * 1024u;
    req.effect_override = -1;
    assert(botbod_wardrobe_validate_install_req(&req, err, sizeof(err)));

    /* 阻断非 http/https、超 19 MiB 与畸形 SHA-256 */
    strcpy(req.url, "file:///etc/passwd");
    assert(!botbod_wardrobe_validate_install_req(&req, err, sizeof(err)));
    strcpy(req.url, "http://192.168.1.10/x");
    req.size_bytes = 19u * 1024u * 1024u + 1u;
    assert(!botbod_wardrobe_validate_install_req(&req, err, sizeof(err)));
    req.size_bytes = 4096u;
    strcpy(req.sha256_hex, "not-a-valid-sha");
    assert(!botbod_wardrobe_validate_install_req(&req, err, sizeof(err)));

    /* 4. 流式 SHA-256 标准 FIPS 180-4 向量校验 */
    botbod_wd_sha256_t sha;
    char hex[65] = {0};
    botbod_wd_sha256_init(&sha);
    botbod_wd_sha256_update(&sha, (const uint8_t *)"a", 1u);
    botbod_wd_sha256_update(&sha, (const uint8_t *)"bc", 2u);
    botbod_wd_sha256_final_hex(&sha, hex);
    assert(strcmp(hex, "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad") == 0);

    uint16_t *fb = (uint16_t *)calloc(466u * 466u, sizeof(uint16_t));
    assert(fb != NULL);

    /* 5. 60 FPS 纯内存魔法星光变身转场（编织 -> 星芒绽放 -> 归零） */
    botbod_wardrobe_transform_begin("法式默剧装", 1000u);
    botbod_wardrobe_transform_set_progress(60u, 1200u);
    assert(botbod_wardrobe_get_transform_phase() == BOTBOD_TRANSFORM_WEAVING);
    assert(botbod_wardrobe_is_animating());
    memset(fb, 0, 466u * 466u * sizeof(uint16_t));
    assert(botbod_wardrobe_prepare_frame(0, 1250u));
    for (int32_t y0 = 0; y0 < 466; y0 += 32) {
        int32_t y1 = (y0 + 31 < 466) ? (y0 + 31) : 465;
        if (botbod_wardrobe_stripe_needs_overlay(y0, y1)) {
            botbod_wardrobe_overlay_stripe(fb + (size_t)y0 * 466u, 466, y0, y1);
        }
    }
    assert(count_nonzero(fb, 466u * 466u) > 2500u);

    botbod_wardrobe_transform_trigger_burst(2000u);
    assert(botbod_wardrobe_get_transform_phase() == BOTBOD_TRANSFORM_BURST);
    memset(fb, 0, 466u * 466u * sizeof(uint16_t));
    assert(botbod_wardrobe_prepare_frame(0, 2180u));
    botbod_wardrobe_overlay_stripe(fb, 466, 0, 465);
    assert(count_nonzero(fb, 466u * 466u) > 1500u);
    for (uint64_t t = 2240u; t <= 3100u; t += 40u) {
        botbod_wardrobe_tick(t);
    }
    assert(botbod_wardrobe_get_transform_phase() == BOTBOD_TRANSFORM_IDLE);

    /* 6. 极简纯程序化氛围粒子（微雪/细雨/星光/樱花/气泡）与平滑淡入淡出 */
    const char *fxs[] = {"snow", "rain", "sparkles", "sakura", "bubbles"};
    for (size_t i = 0; i < 5u; ++i) {
        assert(botbod_wardrobe_apply_effect_str(fxs[i], false, false, false));
        memset(fb, 0, 466u * 466u * sizeof(uint16_t));
        assert(botbod_wardrobe_prepare_frame(0, 5000u + i * 90u));
        botbod_wardrobe_overlay_stripe(fb, 466, 0, 465);
        assert(count_nonzero(fb, 466u * 466u) > 120u);
    }

    /* 7. 中枢衣橱目录同步、AI 定制进度、压测接管与串口调试命令 */
    botbod_wardrobe_outfit_entry_t cat[2];
    memset(cat, 0, sizeof(cat));
    strcpy(cat[0].id, "default");
    strcpy(cat[0].name_zh, "原版默认");
    strcpy(cat[0].name_en, "Original");
    cat[0].ready = true;
    strcpy(cat[1].id, "astronaut");
    strcpy(cat[1].name_zh, "宇航员太空服");
    strcpy(cat[1].name_en, "Astronaut");
    cat[1].ready = true;
    cat[1].is_custom = true;
    botbod_wardrobe_sync_catalog(cat, 2u, "定制中 45%", "Crafting 45%", true);
    assert(botbod_wardrobe_get_catalog_count() == 2u);
    assert(botbod_wardrobe_get_auto_enabled());

    botbod_wardrobe_set_installed_outfit("french_mime", "法式默剧装", false);
    assert(strcmp(botbod_wardrobe_get_outfit_id(), "french_mime") == 0);

    botbod_wardrobe_set_bench_override(true);
    assert(botbod_wardrobe_get_transform_phase() == BOTBOD_TRANSFORM_WEAVING);
    botbod_wardrobe_set_bench_override(false);
    assert(botbod_wardrobe_get_transform_phase() == BOTBOD_TRANSFORM_IDLE);

    char reply[256] = {0};
    assert(botbod_wardrobe_handle_serial_cmd(">wardrobe", reply, sizeof(reply)));
    assert(strstr(reply, "\"outfit_id\":\"french_mime\"") != NULL);
    assert(botbod_wardrobe_handle_serial_cmd(">wardrobe effect=rain instant=1",
                                             reply, sizeof(reply)));
    assert(strstr(reply, "\"effect\":\"rain\"") != NULL);
    assert(botbod_wardrobe_handle_serial_cmd(">wardrobe effect=bogus", reply, sizeof(reply)));
    assert(strstr(reply, "\"ok\":false") != NULL);
    assert(!botbod_wardrobe_handle_serial_cmd(">status", reply, sizeof(reply)));

    /* 8. JSON 安全转义防注入（含引号与反斜杠的自定义 AI 套装名不得破坏 JSON） */
    botbod_wardrobe_set_installed_outfit("ai_quote_1", "宇航员\"阿波罗\"\\装", false);
    char esc_json[320] = {0};
    botbod_wardrobe_format_json(esc_json, sizeof(esc_json));
    assert(strstr(esc_json, "\\\"阿波罗\\\"\\\\装") != NULL);
    botbod_wardrobe_set_installed_outfit("french_mime", "法式默剧装", false);

    free(fb);
    return 0;
}
""",
        encoding="utf-8",
    )

    exe = tmp_path / "test_wardrobe_host"
    cmd = [
        "cc",
        "-std=c11",
        "-O2",
        "-Wall",
        "-Wextra",
        "-Werror",
        "-fsanitize=address,undefined",
        f"-I{ESP32_DIR / 'main'}",
        f"-I{ESP32_DIR / 'components' / 'botbod_core' / 'include'}",
        f"-I{ESP32_DIR / 'components' / 'botbod_bbhd' / 'include'}",
        str(ESP32_DIR / "main" / "botbod_i18n.c"),
        str(wardrobe_c),
        str(harness_c),
        "-lm",
        "-o",
        str(exe),
    ]
    comp = subprocess.run(cmd, capture_output=True, text=True, check=False)
    assert comp.returncode == 0, f"编译 botbod_wardrobe.c 失败:\n{comp.stdout}\n{comp.stderr}"
    run = subprocess.run([str(exe)], capture_output=True, text=True, check=False)
    assert run.returncode == 0, f"运行 botbod_wardrobe 主机测试失败:\n{run.stdout}\n{run.stderr}"


def test_voice_toggle_deadlock_and_button_isr_guardrails() -> None:
    """严防 WebSocket 发送双向锁序死锁，并确认微雪实体按键启用硬件中断锁存与录音保护。"""
    net_src = (ESP32_DIR / "main" / "botbod_net_bbp.c").read_text(encoding="utf-8")
    board_src = (ESP32_DIR / "main" / "board_waveshare_s3_175c.c").read_text(encoding="utf-8")
    app_src = (ESP32_DIR / "main" / "app_main.c").read_text(encoding="utf-8")

    # 1. 所有 WebSocket 阻塞发送必须通过锁外封装提交，
    # 并通过 PSRAM 异步发包队列解耦按键与 TCP 超时（避免 40ms 误杀连接）
    assert net_src.count("esp_websocket_client_send_text(") == 1, (
        "文本发送须统一收口至锁外 ws_tx_commit_text"
    )
    assert net_src.count("esp_websocket_client_send_bin(") == 1, (
        "音频发送须统一收口至锁外 ws_voice_frame_send_detached"
    )
    assert "BOTBOD_WS_SEND_AUDIO_TIMEOUT_MS 4000u" in net_src
    assert "BOTBOD_VOICE_TX_BATCH_FRAMES    3u" in net_src
    assert "voice_tx_task" in net_src and "voice_tx_enqueue(" in net_src
    assert "try_handle_error_frame(" in net_src and "show_hub_error_to_user(" in net_src
    assert "is_full_summary" in net_src
    assert "static atomic_bool s_voice_turn_reset_pending" in net_src
    assert "static void stop_ws_safe(void)" in net_src

    # 2. ws_event_handler 的错误与断连分支严禁调用 net_tx_lock()，杜绝与 client->lock 反向死锁
    ev_start = net_src.index("case WEBSOCKET_EVENT_ERROR:")
    ev_end = net_src.index("case WEBSOCKET_EVENT_DATA:", ev_start)
    ev_err_disc_block = net_src[ev_start:ev_end]
    assert "net_tx_lock()" not in ev_err_disc_block, "WS 错误/断连回调禁止争抢 s_net_tx_mutex"
    assert "s_voice_turn_reset_pending" in ev_err_disc_block

    # 3. 微雪 1.75C 双实体按键启用硬件边沿中断锁存，防录音期间短按漏边沿
    assert "GPIO_INTR_POSEDGE" in board_src and "GPIO_INTR_NEGEDGE" in board_src
    assert "pwr_btn_isr_handler" in board_src and "boot_btn_isr_handler" in board_src
    assert "atomic_exchange_explicit(&s_isr_talk_press" in board_src

    # 4. 录音循环具备 60 秒自动兜底与异常让出保护，确保按物理键随时可关
    assert "60000ULL" in app_src
    assert "vTaskDelay(pdMS_TO_TICKS(10))" in app_src


def test_downlink_audio_ring_and_speech_sync_guardrails() -> None:
    """守卫下行 128KB PSRAM 异步防抖播报环形缓冲、语境指令解析与声画包络同步节拍器。"""
    net_src = (ESP32_DIR / "main" / "botbod_net_bbp.c").read_text(encoding="utf-8")
    avatar_src = (ESP32_DIR / "main" / "botbod_bbhd_jpeg.c").read_text(encoding="utf-8")

    # 1. 下行音频不得在 WebSocket 回调里直写 I2S 阻塞收网，
    # 必须经 384KB(12秒) 环形缓冲 + 560ms 公网抗抖预缓冲 + bb_audio_play 任务
    assert "BOTBOD_AUDIO_RX_RING_SAMPLES    196608u" in net_src
    assert "BOTBOD_AUDIO_RX_PREBUF_SAMPLES  8960u" in net_src
    assert "WIFI_ALL_CHANNEL_SCAN" in net_src and "WIFI_CONNECT_AP_BY_SIGNAL" in net_src
    assert "audio_play_task" in net_src and '"bb_audio_play"' in net_src
    assert "audio_rx_enqueue_pcm(" in net_src
    assert "botbod_net_stop_audio_playback(" in net_src
    assert "try_handle_avatar_cue_frame(" in net_src
    assert "!botbod_net_is_audio_rx_playing()" in net_src

    # 2. 3D 渲染与活体导演必须真正消费音量包络、语境起手指令与播报期总线礼让
    assert "botbod_avatar_on_speech_cue(" in avatar_src
    assert "botbod_speak_pacer_next_tick(" in avatar_src
    assert "botbod_board_get_audio_level()" in avatar_src
    assert "botbod_net_is_audio_rx_playing()" in avatar_src
    assert "botbod_life_director_override_is_speech_cue(" in avatar_src


def test_firmware_i18n_and_bilingual_portal(tmp_path: Path) -> None:
    """ASan/UBSan 实测固件可扩展多语言词典与中英双语 SoftAP 配网门户。"""
    i18n_c = ESP32_DIR / "main" / "botbod_i18n.c"
    core_srcs = sorted((ESP32_DIR / "components" / "botbod_core" / "src").glob("*.c"))
    assert i18n_c.is_file() and core_srcs

    harness_c = tmp_path / "test_i18n_host.c"
    harness_c.write_text(
        r"""
#include "botbod_core.h"
#include "botbod_i18n.h"
#include <assert.h>
#include <stdbool.h>
#include <stdio.h>
#include <string.h>

static bool has_cjk(const char *s) {
    if (!s) return false;
    const unsigned char *p = (const unsigned char *)s;
    while (*p) {
        if ((p[0] & 0xF0u) == 0xE0u && p[1] && p[2]) {
            unsigned cp = ((unsigned)(p[0] & 0x0Fu) << 12) |
                          ((unsigned)(p[1] & 0x3Fu) << 6) |
                          (unsigned)(p[2] & 0x3Fu);
            if ((cp >= 0x4E00u && cp <= 0x9FFFu) || (cp >= 0x3400u && cp <= 0x4DBFu)) {
                return true;
            }
            p += 3;
            continue;
        }
        p++;
    }
    return false;
}

static int extract_fmt_sig(const char *s, char *out, size_t cap) {
    int count = 0;
    size_t pos = 0;
    for (const char *p = s; p && *p; ++p) {
        if (*p != '%') continue;
        ++p;
        if (*p == '%') continue;
        while (*p && ((*p >= '0' && *p <= '9') ||
                      *p == '-' || *p == '+' || *p == '.' || *p == 'l')) {
            ++p;
        }
        if (*p && pos + 2 < cap) {
            out[pos++] = *p;
            count++;
        }
    }
    out[pos] = '\0';
    return count;
}

int main(void) {
    /* 1. BCP-47 归一化与非法语言码拦截 */
    botbod_lang_t parsed = BOTBOD_LANG_ZH_CN;
    assert(botbod_i18n_parse_code("en", &parsed) && parsed == BOTBOD_LANG_EN);
    assert(botbod_i18n_parse_code("en-US", &parsed) && parsed == BOTBOD_LANG_EN);
    assert(botbod_i18n_parse_code("EN_gb", &parsed) && parsed == BOTBOD_LANG_EN);
    assert(botbod_i18n_parse_code("zh", &parsed) && parsed == BOTBOD_LANG_ZH_CN);
    assert(botbod_i18n_parse_code("zh-CN", &parsed) && parsed == BOTBOD_LANG_ZH_CN);
    assert(botbod_i18n_parse_code("zh_Hans", &parsed) && parsed == BOTBOD_LANG_ZH_CN);
    assert(!botbod_i18n_parse_code("fr-FR", &parsed));
    assert(!botbod_i18n_parse_code("", &parsed));
    assert(!botbod_i18n_parse_code(NULL, &parsed));

    /* 2. 语言切换与元数据校验 */
    botbod_i18n_set_lang(BOTBOD_LANG_ZH_CN);
    assert(strcmp(botbod_i18n_get_code(BOTBOD_LANG_ZH_CN), "zh") == 0);
    assert(strcmp(botbod_i18n_get_bcp47(BOTBOD_LANG_ZH_CN), "zh-CN") == 0);
    assert(strcmp(botbod_i18n_get_code(BOTBOD_LANG_EN), "en") == 0);
    assert(strcmp(botbod_i18n_get_bcp47(BOTBOD_LANG_EN), "en") == 0);
    assert(strcmp(botbod_i18n_get_native_name(BOTBOD_LANG_EN), "English") == 0);
    assert(botbod_i18n_next_lang(BOTBOD_LANG_ZH_CN) == BOTBOD_LANG_EN);
    assert(botbod_i18n_next_lang(BOTBOD_LANG_EN) == BOTBOD_LANG_ZH_CN);

    /* 3. 词典全枚举非空、英文列零中文残留、printf 占位符 100% 对齐 */
    for (int i = 0; i < (int)BB_STR_COUNT; ++i) {
        const char *zh = bb_tr_lang((bb_str_id_t)i, BOTBOD_LANG_ZH_CN);
        const char *en = bb_tr_lang((bb_str_id_t)i, BOTBOD_LANG_EN);
        assert(zh != NULL && zh[0] != '\0');
        assert(en != NULL && en[0] != '\0');
        assert(!has_cjk(en));
        char sig_zh[32], sig_en[32];
        int c_zh = extract_fmt_sig(zh, sig_zh, sizeof(sig_zh));
        int c_en = extract_fmt_sig(en, sig_en, sizeof(sig_en));
        assert(c_zh == c_en);
        assert(strcmp(sig_zh, sig_en) == 0);
    }

    /* 4. 越界键安全回退空串而不崩溃 */
    assert(strcmp(bb_tr_lang(BB_STR_COUNT, BOTBOD_LANG_EN), "") == 0);

    /* 5. SoftAP 手机配网门户英文版渲染、零中文残留、语言互切与防 XSS */
    char html_en[16384];
    size_t n_en = botbod_portal_render_html_lang(
        "bb-175c-test", "BotBod-Setup-1234", "http://192.168.1.2:8080/?q=<xss>", true,
        html_en, sizeof(html_en));
    assert(n_en > 1000u && n_en < sizeof(html_en));
    assert(strstr(html_en, "<html lang=\"en\">") != NULL);
    assert(strstr(html_en, "Wi-Fi Setup") != NULL);
    assert(strstr(html_en, "?lang=zh") != NULL);
    assert(strstr(html_en, "&lt;xss&gt;") != NULL);

    /* 去掉顶部语言切换按钮里的“简体中文”后，英文配网页正文必须 0 汉字 */
    char *sw = strstr(html_en, "简体中文");
    assert(sw != NULL);
    memset(sw, ' ', strlen("简体中文"));
    assert(!has_cjk(html_en));

    /* 中文版保持向后兼容 */
    char html_zh[16384];
    size_t n_zh = botbod_portal_render_html(
        "bb-175c-test", "BotBod-Setup-1234", "http://192.168.1.2:8080",
        html_zh, sizeof(html_zh));
    assert(n_zh > 1000u && n_zh < sizeof(html_zh));
    assert(strstr(html_zh, "<html lang=\"zh-CN\">") != NULL);
    assert(strstr(html_zh, "?lang=en") != NULL);
    assert(strstr(html_zh, "保存并连接中枢") != NULL);

    /* 6. RFC 9110 Accept-Language q 权重排序、超长头解析与非支持外语英文兜底 */
    assert(botbod_i18n_match_accept_language(
        "en-US,en;q=0.9,zh-CN;q=0.8", BOTBOD_LANG_ZH_CN) == BOTBOD_LANG_EN);
    assert(botbod_i18n_match_accept_language(
        "zh-CN;q=0.5, en;q=0.9", BOTBOD_LANG_ZH_CN) == BOTBOD_LANG_EN);
    assert(botbod_i18n_match_accept_language(
        "en;q=0.3, zh-CN;q=0.8", BOTBOD_LANG_EN) == BOTBOD_LANG_ZH_CN);
    assert(botbod_i18n_match_accept_language(
        "zh-CN;q=0, en;q=0.5", BOTBOD_LANG_ZH_CN) == BOTBOD_LANG_EN);
    assert(botbod_i18n_match_accept_language(
        "zh-CN;q=0", BOTBOD_LANG_ZH_CN) == BOTBOD_LANG_EN);
    assert(botbod_i18n_match_accept_language(
        "en;q=0", BOTBOD_LANG_EN) == BOTBOD_LANG_ZH_CN);
    assert(botbod_i18n_match_accept_language(
        "zh-CN;q=0.9, en;q=0.5, zh-CN;q=0", BOTBOD_LANG_ZH_CN) == BOTBOD_LANG_EN);
    assert(botbod_i18n_match_accept_language(
        "fr-FR,de;q=0.9,es;q=0.8", BOTBOD_LANG_ZH_CN) == BOTBOD_LANG_EN);
    assert(botbod_i18n_match_accept_language(
        "ja-JP,ko;q=0.7", BOTBOD_LANG_ZH_CN) == BOTBOD_LANG_EN);
    assert(botbod_i18n_match_accept_language("", BOTBOD_LANG_ZH_CN) == BOTBOD_LANG_ZH_CN);
    assert(botbod_i18n_match_accept_language("*", BOTBOD_LANG_ZH_CN) == BOTBOD_LANG_ZH_CN);
    assert(botbod_i18n_match_accept_language(
        "fr-FR;q=0.9,de-DE;q=0.85,es-ES;q=0.8,it-IT;q=0.75,pt-BR;q=0.7,nl-NL;q=0.65,zh-CN;q=0.6",
        BOTBOD_LANG_EN) == BOTBOD_LANG_ZH_CN);

    /* 7. SoftAP 表单与存储错误双语返回（英文模式 0 汉字，中文模式保持兼容） */
    botbod_portal_form_t form;
    char err_en[128] = "";
    char err_zh[128] = "";
    assert(!botbod_portal_parse_urlencoded_lang(
        "ssid=Test&pass=123", 18u, true, &form, err_en, sizeof(err_en)));
    assert(err_en[0] != '\0' && !has_cjk(err_en) && strstr(err_en, "password") != NULL);
    assert(!botbod_portal_parse_urlencoded_lang(
        "ssid=Test&pass=123", 18u, false, &form, err_zh, sizeof(err_zh)));
    assert(has_cjk(err_zh));

    assert(!botbod_portal_parse_urlencoded_lang(
        "ssid=Test&hub_url=ftp://bad", 27u, true, &form, err_en, sizeof(err_en)));
    assert(err_en[0] != '\0' && !has_cjk(err_en) && strstr(err_en, "Hub URL") != NULL);

    assert(!botbod_portal_parse_urlencoded_lang(
        "ssid=Test&token=badtok", 22u, true, &form, err_en, sizeof(err_en)));
    assert(err_en[0] != '\0' && !has_cjk(err_en) && strstr(err_en, "bbsdk_") != NULL);

    botbod_portal_wipe_form(&form);
    assert(!botbod_portal_apply_form_lang(&form, true, err_en, sizeof(err_en)));
    assert(err_en[0] != '\0' && !has_cjk(err_en) && strstr(err_en, "SSID") != NULL);

    /* 8. 串口 >lang= 支持标准 BCP-47 代码归一化并拒绝未知语言 */
    botbod_prov_reset_state();
    char reply[128] = "";
    assert(botbod_serial_handle_line(">lang=en-US", reply, sizeof(reply)));
    assert(strcmp(reply, "cmd lang=en -> ok") == 0);
    assert(botbod_serial_handle_line(">lang=zh-CN", reply, sizeof(reply)));
    assert(strcmp(reply, "cmd lang=zh -> ok") == 0);
    assert(botbod_serial_handle_line(">lang=EN_gb", reply, sizeof(reply)));
    assert(strcmp(reply, "cmd lang=en -> ok") == 0);
    assert(botbod_serial_handle_line(">lang=fr-FR", reply, sizeof(reply)));
    assert(strcmp(reply, "cmd lang=fr-FR -> error") == 0);

    return 0;
}
""",
        encoding="utf-8",
    )

    exe = tmp_path / "test_i18n_host"
    cmd = [
        "cc",
        "-std=c11",
        "-O2",
        "-Wall",
        "-Wextra",
        "-Werror",
        "-fsanitize=address,undefined",
        f"-I{ESP32_DIR / 'main'}",
        f"-I{ESP32_DIR / 'components' / 'botbod_core' / 'include'}",
        str(i18n_c),
        *(str(p) for p in core_srcs),
        str(harness_c),
        "-lm",
        "-lpthread",
        "-o",
        str(exe),
    ]
    comp = subprocess.run(cmd, capture_output=True, text=True, check=False)
    assert comp.returncode == 0, (
        f"编译 firmware i18n/portal 测试失败:\n{comp.stdout}\n{comp.stderr}"
    )
    run = subprocess.run([str(exe)], capture_output=True, text=True, check=False)
    assert run.returncode == 0, (
        f"运行 firmware i18n/portal 测试失败:\n{run.stdout}\n{run.stderr}"
    )

    # 9. 源码级门控：SoftAP 256 字节缓冲与 UTF-8 响应头、BBP-Lite 双向语言上报、字库脚本覆盖词典
    softap_src = (ESP32_DIR / "main" / "botbod_softap_mdns.c").read_text(encoding="utf-8")
    assert "char hdr[256]" in softap_src
    assert "ESP_ERR_HTTPD_RESULT_TRUNC" in softap_src
    assert "botbod_i18n_match_accept_language(" in softap_src
    assert "botbod_portal_parse_urlencoded_lang(" in softap_src
    assert "botbod_portal_apply_form_lang(" in softap_src
    assert "text/plain; charset=utf-8" in softap_src

    net_src = (ESP32_DIR / "main" / "botbod_net_bbp.c").read_text(encoding="utf-8")
    assert "void botbod_net_report_lang(" in net_src
    assert r'"\"widget_id\":\"sys.lang\""' in net_src or r'\"widget_id\":\"sys.lang\"' in net_src
    assert 'cJSON_AddStringToObject(pl, "lang", cur_bcp47)' in net_src

    app_src = (ESP32_DIR / "main" / "app_main.c").read_text(encoding="utf-8")
    assert "botbod_net_report_lang(" in app_src
    assert "BOTBOD_DEFAULT_LANG_INIT" in app_src

    font_src = (ESP32_DIR / "scripts" / "gen_ui_fonts.py").read_text(encoding="utf-8")
    assert '"botbod_i18n.c"' in font_src




