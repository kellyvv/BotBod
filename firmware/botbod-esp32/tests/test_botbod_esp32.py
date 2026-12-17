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
    """守卫下行 384KB PSRAM 异步防抖播报环形缓冲、自适应预缓冲、
    采样时钟遥测、语境指令与主动通知静默门控。
    """
    net_src = (ESP32_DIR / "main" / "botbod_net_bbp.c").read_text(encoding="utf-8")
    avatar_src = (ESP32_DIR / "main" / "botbod_bbhd_jpeg.c").read_text(encoding="utf-8")
    app_src = (ESP32_DIR / "main" / "app_main.c").read_text(encoding="utf-8")
    menu_src = (ESP32_DIR / "main" / "botbod_ui_menu.c").read_text(encoding="utf-8")

    # 1. 下行音频不得在 WebSocket 回调里直写 I2S 阻塞收网，
    # 必须经 384KB(12秒) 环形缓冲 + 120/240/560ms 动态自适应预缓冲
    # （默认 240ms/180ms）+ bb_audio_play 任务
    assert "BOTBOD_AUDIO_RX_RING_SAMPLES         196608u" in net_src
    assert "s_arx_prebuf_ms = ATOMIC_VAR_INIT(BOTBOD_AUDIO_PREBUF_DEF_MS)" in net_src
    assert "s_arx_rebuf_ms = ATOMIC_VAR_INIT(BOTBOD_AUDIO_REBUF_DEF_MS)" in net_src
    assert "s_arx_short_eos_immediate = ATOMIC_VAR_INIT(true)" in net_src
    assert "WIFI_ALL_CHANNEL_SCAN" in net_src and "WIFI_CONNECT_AP_BY_SIGNAL" in net_src
    assert "audio_play_task" in net_src and '"bb_audio_play"' in net_src
    assert "audio_rx_enqueue_pcm(" in net_src
    assert "botbod_net_stop_audio_playback(" in net_src
    assert "botbod_net_stop_audio_with_receipt(" in net_src
    assert "botbod_net_get_playout_progress(" in net_src
    assert "try_handle_avatar_cue_frame(" in net_src
    assert "try_handle_audio_config_frame(" in net_src
    assert "try_handle_proactive_notice_frame(" in net_src
    assert "send_audio_progress_event(" in net_src
    assert "audio_telem_enqueue_progress(" in net_src
    assert "audio_telem_enqueue_played(" in net_src
    assert "audio_telem_drain_once(" in net_src
    assert "s_hub_supports_audio_telemetry" in net_src
    assert "botbod_audio_select_default_profile(" in net_src
    assert "botbod_audio_escalate_on_underrun(" in net_src
    assert 'strncmp(ref_id, "aprg-", 5) == 0' in net_src
    # 实时放音线程 audio_play_task 内严禁任何同步 WebSocket 发包，杜绝跨洋阻塞饿死 I2S
    play_start = net_src.index("static void audio_play_task(void *arg)")
    play_end = net_src.index("void botbod_net_push_voice_pcm(", play_start)
    play_body = net_src[play_start:play_end]
    assert "send_audio_progress_event(" not in play_body
    assert "send_audio_played_receipt(" not in play_body
    assert "ws_tx_commit_text(" not in play_body
    assert "send_proactive_notice_ui_state(" in net_src
    assert '"audio.config"' in net_src
    assert '"audio.progress"' in net_src
    assert '"audio.played"' in net_src
    assert '"proactive.notice"' in net_src
    assert '"stopped_by_user"' in net_src
    assert '"prebuf_ms"' in net_src
    assert '"sample_rate_hz"' in net_src
    assert "!botbod_net_is_audio_rx_playing()" in net_src

    # 2. 播报态按 PWR 停声键须本地清队回报 stopped_by_user 且保留回复摘要（不偷开录音）
    assert "else if (!talking && botbod_net_is_audio_rx_playing())" in app_src
    assert "botbod_net_stop_audio_with_receipt(true);" in app_src
    assert "botbod_ui_menu_keep_reply_summary_on_stop();" in app_src
    assert "botbod_ui_menu_set_proactive_notice(" in menu_src
    assert "botbod_ui_menu_get_proactive_notice(" in menu_src
    assert "botbod_ui_menu_get_proactive_badge_count(" in menu_src

    # 3. 3D 渲染与活体导演必须真正消费音量包络、语境起手指令与播报期总线礼让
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


def test_stage2_adaptive_audio_and_proactive_notice_host(tmp_path: Path) -> None:
    """ASan/UBSan 实盘验证第二阶段自适应下行预缓冲（120/240/560ms）、
    短句 EOS 立即起播与主动消息夜间不亮屏策略。
    """
    ui_core_c = ESP32_DIR / "components" / "botbod_core" / "src" / "botbod_ui_core.c"
    assert ui_core_c.is_file()

    harness_c = tmp_path / "test_stage2_host.c"
    harness_c.write_text(
        r"""
#include "botbod_core.h"
#include <assert.h>
#include <stdbool.h>
#include <stdint.h>
#include <string.h>

int main(void) {
    /* 1. 默认档位 240 ms 预缓冲 / 180 ms 再蓄水 / 短句 EOS 立即起播 */
    botbod_audio_prebuf_cfg_t cfg = {
        .prebuf_ms = BOTBOD_AUDIO_PREBUF_DEF_MS,
        .rebuf_ms = BOTBOD_AUDIO_REBUF_DEF_MS,
        .short_eos_immediate = true,
        .generation = 0u,
    };
    assert(cfg.prebuf_ms == 240u && cfg.rebuf_ms == 180u);

    /* 未达 240ms(3840 样本)且无 EOS、未超时 -> 继续蓄水 */
    assert(!botbod_audio_should_start_playout(3200u, false, false, 100ULL, 16000u, &cfg));
    /* 达 240ms(3840 样本) -> 起播 */
    assert(botbod_audio_should_start_playout(3840u, false, false, 100ULL, 16000u, &cfg));
    /* 短句收到 EOS（仅 320 样本 = 20ms）-> 立即起播 */
    assert(botbod_audio_should_start_playout(320u, false, true, 20ULL, 16000u, &cfg));
    /* 超时 750ms 兜底放行 */
    assert(botbod_audio_should_start_playout(320u, false, false, 750ULL, 16000u, &cfg));
    /* 空缓冲即使 EOS 也绝不起播 */
    assert(!botbod_audio_should_start_playout(0u, false, true, 900ULL, 16000u, &cfg));

    /* 再蓄水态按 180ms(2880 样本) 判断 */
    assert(!botbod_audio_should_start_playout(2560u, true, false, 100ULL, 16000u, &cfg));
    assert(botbod_audio_should_start_playout(2880u, true, false, 100ULL, 16000u, &cfg));

    /* 2. audio.config 120 / 240 / 560 ms 动态切档、rebuf 裁剪与关闭短句 EOS */
    botbod_audio_normalize_config(120u, false, 0u, true, true, true, 5u, &cfg);
    assert(
        cfg.prebuf_ms == 120u && cfg.rebuf_ms == 100u &&
        cfg.short_eos_immediate && cfg.generation == 5u
    );
    assert(botbod_audio_should_start_playout(1920u, false, false, 50ULL, 16000u, &cfg));
    assert(!botbod_audio_should_start_playout(1600u, false, false, 50ULL, 16000u, &cfg));

    botbod_audio_normalize_config(560u, true, 999u, true, false, true, 7u, &cfg);
    assert(
        cfg.prebuf_ms == 560u && cfg.rebuf_ms == 560u &&
        !cfg.short_eos_immediate && cfg.generation == 7u
    );
    /* short_eos_immediate=false 时短句 EOS 不再提前起播，需等满 560ms(8960 样本) 或超时兜底 */
    assert(!botbod_audio_should_start_playout(640u, false, true, 100ULL, 16000u, &cfg));
    assert(botbod_audio_should_start_playout(8960u, false, false, 100ULL, 16000u, &cfg));

    /* 非法低值 rebuf 裁剪至 80 ms，非标准 prebuf 归入最近合法三档 */
    botbod_audio_normalize_config(200u, true, 20u, false, true, false, 0u, &cfg);
    assert(cfg.prebuf_ms == 240u && cfg.rebuf_ms == 80u && cfg.generation == 7u);

    /* 2b. 公网/局域网默认档位识别与本地连续欠载原地自升档 */
    assert(botbod_audio_is_wan_ws_url("wss://botbod.example.com/ws/bbp-lite/v1"));
    assert(botbod_audio_is_wan_ws_url("WSS://172.32.0.1:443/ws/bbp-lite/v1"));
    assert(botbod_audio_is_wan_ws_url("wss://172.15.0.1/ws"));
    assert(!botbod_audio_is_wan_ws_url("ws://botbod.example.com/ws/bbp-lite/v1"));
    assert(!botbod_audio_is_wan_ws_url("ws://192.168.3.22:8080/ws/bbp-lite/v1"));
    assert(!botbod_audio_is_wan_ws_url("wss://192.168.3.22:8443/ws/bbp-lite/v1"));
    assert(!botbod_audio_is_wan_ws_url("wss://10.0.0.8/ws"));
    assert(!botbod_audio_is_wan_ws_url("wss://172.16.1.2/ws"));
    assert(!botbod_audio_is_wan_ws_url("wss://172.31.255.1/ws"));
    assert(!botbod_audio_is_wan_ws_url("wss://127.0.0.1:8443/ws"));
    assert(!botbod_audio_is_wan_ws_url("wss://localhost:8443/ws"));
    assert(!botbod_audio_is_wan_ws_url("wss://[::1]:8443/ws"));
    assert(!botbod_audio_is_wan_ws_url("wss://botbod.local:8443/ws"));

    botbod_audio_prebuf_cfg_t prof = {0};
    botbod_audio_select_default_profile("wss://botbod.example.com/ws/bbp-lite/v1", &prof);
    assert(prof.prebuf_ms == 560u && prof.rebuf_ms == 320u && prof.short_eos_immediate);
    botbod_audio_select_default_profile("ws://192.168.3.22:8080/ws/bbp-lite/v1", &prof);
    assert(prof.prebuf_ms == 240u && prof.rebuf_ms == 180u && prof.short_eos_immediate);

    prof.prebuf_ms = 120u;
    prof.rebuf_ms = 100u;
    assert(botbod_audio_escalate_on_underrun(&prof));
    assert(prof.prebuf_ms == 240u && prof.rebuf_ms == 180u);
    assert(botbod_audio_escalate_on_underrun(&prof));
    assert(prof.prebuf_ms == 560u && prof.rebuf_ms == 320u);
    assert(botbod_audio_escalate_on_underrun(&prof));
    assert(prof.prebuf_ms == 560u && prof.rebuf_ms == 420u);
    assert(botbod_audio_escalate_on_underrun(&prof));
    assert(prof.prebuf_ms == 560u && prof.rebuf_ms == 560u);
    assert(!botbod_audio_escalate_on_underrun(&prof));

    /* 3. proactive.notice 静默播报门控与夜间免打扰不亮屏硬校验 */
    botbod_proactive_notice_t n;
    botbod_proactive_policy_t p;
    memset(&n, 0, sizeof(n));
    strcpy(n.notice_id, "ntc-night-1");
    strcpy(n.category, "proactive");
    strcpy(n.urgency, "normal");
    strcpy(n.title, "夜间构建完成");
    strcpy(n.summary, "全部测试通过");
    n.silent_only = true;
    n.wake_screen = false;
    n.badge_count = 2u;

    /* 休眠 + wake_screen=false + silent_only=true -> 绝不发声、绝不亮屏、ui_state="idle" */
    botbod_proactive_eval_policy(&n, false, true, &p);
    assert(!p.allow_audio);
    assert(!p.allow_wake_screen);
    assert(p.record_badge);
    assert(strcmp(p.ui_state, "idle") == 0);

    /* 亮屏 + silent_only=true -> 绝不发声、不调用唤醒、ui_state="shown" */
    botbod_proactive_eval_policy(&n, false, false, &p);
    assert(!p.allow_audio);
    assert(!p.allow_wake_screen);
    assert(strcmp(p.ui_state, "shown") == 0);

    /* 本地 DND 开启 + silent_only=false + wake_screen=true + normal 级别 -> 绝不发声且夜间不亮屏 */
    n.silent_only = false;
    n.wake_screen = true;
    botbod_proactive_eval_policy(&n, true, true, &p);
    assert(!p.allow_audio);
    assert(!p.allow_wake_screen);
    assert(strcmp(p.ui_state, "idle") == 0);

    /* 本地非 DND + silent_only=false + wake_screen=true + 休眠 -> 允许亮屏、ui_state="shown" */
    botbod_proactive_eval_policy(&n, false, true, &p);
    assert(p.allow_audio);
    assert(p.allow_wake_screen);
    assert(strcmp(p.ui_state, "shown") == 0);

    /* 紧急告警 critical 在本地 DND 下：
     * 若 wake_screen=false 仍绝不亮屏；wake_screen=true 时允许亮屏但仍禁声 */
    strcpy(n.urgency, "critical");
    n.wake_screen = false;
    botbod_proactive_eval_policy(&n, true, true, &p);
    assert(!p.allow_audio);
    assert(!p.allow_wake_screen);
    n.wake_screen = true;
    botbod_proactive_eval_policy(&n, true, true, &p);
    assert(!p.allow_audio);
    assert(p.allow_wake_screen);
    assert(strcmp(p.ui_state, "shown") == 0);

    return 0;
}
""",
        encoding="utf-8",
    )

    exe = tmp_path / "test_stage2_host"
    cmd = [
        "cc",
        "-std=c11",
        "-O2",
        "-Wall",
        "-Wextra",
        "-Werror",
        "-fsanitize=address,undefined",
        f"-I{ESP32_DIR / 'components' / 'botbod_core' / 'include'}",
        str(ui_core_c),
        str(harness_c),
        "-lpthread",
        "-o",
        str(exe),
    ]
    comp = subprocess.run(cmd, capture_output=True, text=True, check=False)
    assert comp.returncode == 0, f"编译第二阶段主机测试失败:\n{comp.stdout}\n{comp.stderr}"
    run = subprocess.run([str(exe)], capture_output=True, text=True, check=False)
    assert run.returncode == 0, f"运行第二阶段主机测试失败:\n{run.stdout}\n{run.stderr}"

    # 校验 proactive.notice 处理函数中严禁绕过 policy.allow_wake_screen
    # 直接调用 botbod_app_poke_activity
    net_src = (ESP32_DIR / "main" / "botbod_net_bbp.c").read_text(encoding="utf-8")
    pn_start = net_src.index("try_handle_proactive_notice_frame(")
    pn_end = net_src.index("static void handle_ws_text_frame(", pn_start)
    pn_block = net_src[pn_start:pn_end]
    assert pn_block.count("botbod_app_poke_activity();") == 1
    assert "if (policy.allow_wake_screen)" in pn_block
    assert "botbod_board_is_display_asleep()" in pn_block
    assert "botbod_app_get_dnd()" in pn_block


def test_p0_p1_audio_stop_gate_subtitle_clock_mic_lock_and_notice_ack(tmp_path: Path) -> None:
    """ASan/UBSan 实测停声屏蔽门控与采样时钟字幕翻页，
    并校验麦克风互斥锁、turn.cancel 与待阅已阅确认接线。
    """
    ui_core_c = ESP32_DIR / "components" / "botbod_core" / "src" / "botbod_ui_core.c"
    harness_c = tmp_path / "test_p0_p1_fw_host.c"
    harness_c.write_text(
        r"""
#include "botbod_core.h"
#include <assert.h>
#include <stdbool.h>
#include <stdint.h>
#include <string.h>

int main(void) {
    /* 1. 停声屏蔽门控：用户按停声后，在途旧帧及旧流尾帧一律丢弃，绝不复播 */
    botbod_audio_rx_gate_t gate;
    botbod_audio_rx_gate_reset(&gate);
    assert(botbod_audio_rx_gate_allow_frame(&gate, 1u, false, 1000ULL));

    botbod_audio_rx_gate_on_user_stop(&gate, 1u, 2000ULL);
    assert(!botbod_audio_rx_gate_allow_frame(&gate, 1u, false, 2020ULL));
    assert(!botbod_audio_rx_gate_allow_frame(&gate, 1u, false, 2080ULL));
    /* 旧流尾帧本身也被拒绝，但记录 saw_eos_after_stop */
    assert(!botbod_audio_rx_gate_allow_frame(&gate, 1u, true, 2120ULL));
    /* 旧流尾帧之后的下一帧新流自动解除屏蔽放行 */
    assert(botbod_audio_rx_gate_allow_frame(&gate, 1u, false, 2200ULL));

    /* 2. 再次按停声，若中枢下发新代次 audio.config（gen=2 > stopped_gen=1）立刻解除屏蔽 */
    botbod_audio_rx_gate_on_user_stop(&gate, 1u, 3000ULL);
    assert(!botbod_audio_rx_gate_allow_frame(&gate, 1u, false, 3050ULL));
    botbod_audio_rx_gate_on_new_stream(&gate, 2u);
    assert(botbod_audio_rx_gate_allow_frame(&gate, 2u, false, 3060ULL));

    /* 3. 再次按停声，旧代次（1 <= 2）不能误解封 */
    botbod_audio_rx_gate_on_user_stop(&gate, 2u, 4000ULL);
    botbod_audio_rx_gate_on_new_stream(&gate, 1u);
    assert(!botbod_audio_rx_gate_allow_frame(&gate, 2u, false, 4100ULL));
    /* 超 2500ms 安全窗口兜底放行，防永久静音 */
    assert(botbod_audio_rx_gate_allow_frame(&gate, 2u, false, 6600ULL));

    /* 3b. 同回合滞后 turn.delta / turn.ack 绝不允许解锁停声门控，新回合或新代次立即解锁 */
    botbod_audio_rx_gate_on_user_stop_id(&gate, 3u, "turn-old-99", 7000ULL);
    assert(botbod_audio_rx_gate_is_stopped_stream(&gate, "turn-old-99"));
    assert(!botbod_audio_rx_gate_is_stopped_stream(&gate, "turn-new-100"));
    /* 同一被停声回合滞后包（gen=0 或 gen<=3）必须被拒绝且保持门控锁定 */
    assert(!botbod_audio_rx_gate_on_new_stream_id(&gate, 0u, "turn-old-99"));
    assert(!botbod_audio_rx_gate_on_new_stream_id(&gate, 3u, "turn-old-99"));
    assert(!botbod_audio_rx_gate_allow_frame(&gate, 3u, false, 7050ULL));
    /* 全新回合 turn-new-100（gen=0）立即解锁并清除旧回合记录 */
    assert(botbod_audio_rx_gate_on_new_stream_id(&gate, 0u, "turn-new-100"));
    assert(!botbod_audio_rx_gate_is_stopped_stream(&gate, "turn-old-99"));
    assert(botbod_audio_rx_gate_allow_frame(&gate, 3u, false, 7060ULL));
    /* 中枢交接/语音停声屏障（gen=4）拦截同代次旧帧，直到严格更大代次 gen=5 解锁 */
    botbod_audio_rx_gate_on_user_stop_id(&gate, 4u, "tts-handoff", 8000ULL);
    assert(!botbod_audio_rx_gate_on_new_stream_id(&gate, 4u, "tts-handoff"));
    assert(!botbod_audio_rx_gate_allow_frame(&gate, 4u, false, 8040ULL));
    assert(botbod_audio_rx_gate_on_new_stream_id(&gate, 5u, "tts-next"));
    assert(botbod_audio_rx_gate_allow_frame(&gate, 5u, false, 8050ULL));

    /* 4. 硬件采样时钟驱动多页字幕单调翻页 */
    const uint32_t durs[3] = {2000u, 2500u, 3000u};
    /* 16000 Hz 下 16000 样本 = 1000 ms -> 第 0 页 */
    assert(botbod_subtitle_page_for_playout(16000u, 16000u, durs, 3u, 0u) == 0u);
    /* 32000 样本 = 2000 ms -> 推进到第 1 页 */
    assert(botbod_subtitle_page_for_playout(32000u, 16000u, durs, 3u, 0u) == 1u);
    /* 72000 样本 = 4500 ms -> 推进到第 2 页 */
    assert(botbod_subtitle_page_for_playout(72000u, 16000u, durs, 3u, 1u) == 2u);
    /* 即使样本回调抖动也不会向回翻页 */
    assert(botbod_subtitle_page_for_playout(1000u, 16000u, durs, 3u, 2u) == 2u);

    /* 5. proactive_notice 结构体支持 job_id 与 command_id 透传字段 */
    botbod_proactive_notice_t pn;
    memset(&pn, 0, sizeof(pn));
    strcpy(pn.notice_id, "ntc-1");
    strcpy(pn.job_id, "job-42");
    strcpy(pn.command_id, "cmd-99");
    assert(strcmp(pn.job_id, "job-42") == 0);
    assert(strcmp(pn.command_id, "cmd-99") == 0);
    return 0;
}
""",
        encoding="utf-8",
    )

    exe = tmp_path / "test_p0_p1_fw_host"
    cmd = [
        "cc",
        "-std=c11",
        "-O2",
        "-Wall",
        "-Wextra",
        "-Werror",
        "-fsanitize=address,undefined",
        f"-I{ESP32_DIR / 'components' / 'botbod_core' / 'include'}",
        str(ui_core_c),
        str(harness_c),
        "-lpthread",
        "-o",
        str(exe),
    ]
    comp = subprocess.run(cmd, capture_output=True, text=True, check=False)
    assert comp.returncode == 0, f"编译 P0/P1 固件主机测试失败:\n{comp.stdout}\n{comp.stderr}"
    run = subprocess.run([str(exe)], capture_output=True, text=True, check=False)
    assert run.returncode == 0, f"运行 P0/P1 固件主机测试失败:\n{run.stdout}\n{run.stderr}"

    # 校验微雪板级独立麦克风互斥锁、合法错误码与环境音二次检查（P1-1）
    board_src = (ESP32_DIR / "main" / "board_waveshare_s3_175c.c").read_text(encoding="utf-8")
    assert "ESP_CODEC_DEV_DRV_NOT_PERMITTED" not in board_src
    assert "ESP_CODEC_DEV_WRONG_STATE" in board_src
    assert "static SemaphoreHandle_t s_mic_mutex = NULL;" in board_src
    read_blk = board_src[
        board_src.index("int botbod_board_audio_read(") : board_src.index(
            "int botbod_board_audio_probe_ambient("
        )
    ]
    probe_blk = board_src[
        board_src.index("int botbod_board_audio_probe_ambient(") : board_src.index(
            "int botbod_board_audio_write("
        )
    ]
    mute_blk = board_src[board_src.index("void botbod_board_set_mic_muted(") :]
    assert "mic_ctl_lock();" in read_blk and "mic_ctl_unlock();" in read_blk
    assert "mic_ctl_lock();" in probe_blk and "mic_ctl_unlock();" in probe_blk
    assert "mic_ctl_lock();" in mute_blk and "esp_codec_dev_close(s_mic_dev);" in mute_blk

    app_src = (ESP32_DIR / "main" / "app_main.c").read_text(encoding="utf-8")
    probe_call_idx = app_src.index("botbod_board_audio_probe_ambient(")
    assert (
        "if (n > 0 && !botbod_app_get_mic_muted())"
        in app_src[probe_call_idx : probe_call_idx + 240]
    )

    # 校验停声发 turn.cancel + 停声门控（含同回合滞后包与交接/语音停声）
    # + audio_played_ack + device.speak 诚实回执 + 主动通知已阅回传
    net_src = (ESP32_DIR / "main" / "botbod_net_bbp.c").read_text(encoding="utf-8")
    assert '"audio_played_ack"' in net_src
    assert "botbod_audio_rx_gate_on_user_stop_id(" in net_src
    assert "botbod_audio_rx_gate_on_new_stream_id(" in net_src
    assert "botbod_audio_rx_gate_is_stopped_stream(" in net_src
    assert "botbod_audio_rx_gate_allow_frame(" in net_src
    assert 'strcmp(reason, "voice_stop_playout") == 0' in net_src
    assert 'send_turn_cancel_for_id(msg_id, "user_interrupt");' in net_src
    assert r'\"subtitle_shown\":true,\"audio_played\":false' in net_src
    assert "void botbod_net_send_proactive_notice_ack(" in net_src
    assert 'cJSON_AddStringToObject(pl, "state", "interacted");' in net_src
    assert 'cJSON_AddStringToObject(pl, "selected_action_id", "proactive_ack");' in net_src

    menu_src = (ESP32_DIR / "main" / "botbod_ui_menu.c").read_text(encoding="utf-8")
    assert "botbod_net_get_playout_progress(&play_prog)" in menu_src
    assert "botbod_subtitle_page_for_playout(" in menu_src
    assert "botbod_net_send_proactive_notice_ack(" in menu_src


def test_voice_session_realtime_call_echo_gate_and_barge_in_host(tmp_path: Path) -> None:
    """ASan/UBSan 穷举验证 voice.session 实时语音通话状态机、播报期防回声门控、
    按键/云端双向瞬时打断、旧云端兼容降级，以及与真实 Hub 网关 Schema/Translator 端到端契约。
    """
    import asyncio
    import sys

    ui_core_c = ESP32_DIR / "components" / "botbod_core" / "src" / "botbod_ui_core.c"
    vs_core_c = ESP32_DIR / "components" / "botbod_core" / "src" / "botbod_voice_session.c"
    assert ui_core_c.is_file() and vs_core_c.is_file()

    harness_c = tmp_path / "test_voice_session_host.c"
    harness_c.write_text(
        r"""
#include "botbod_core.h"
#include <assert.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>

int main(void) {
    /* 1. bot.list realtime_voice 能力同步与切换校验 */
    botbod_ui_core_reset();
    assert(!botbod_ui_active_bot_supports_realtime_voice());

    botbod_ui_bot_entry_t bots[2];
    memset(bots, 0, sizeof(bots));
    strcpy(bots[0].id, "grok-bot");
    strcpy(bots[0].display_name, "xAI Grok Bot");
    bots[0].realtime_voice = false;
    strcpy(bots[1].id, "coze");
    strcpy(bots[1].display_name, "字节扣子");
    bots[1].realtime_voice = true;

    assert(botbod_ui_update_bots(bots, 2u, "grok-bot"));
    assert(!botbod_ui_active_bot_supports_realtime_voice());
    assert(!botbod_ui_get_bot_realtime_voice("grok-bot"));
    assert(botbod_ui_get_bot_realtime_voice("coze"));

    assert(botbod_ui_set_active_bot("coze", NULL));
    assert(botbod_ui_active_bot_supports_realtime_voice());

    char next_id[BOTBOD_BOT_ID_MAX + 1] = "";
    assert(botbod_ui_cycle_next_bot(next_id, sizeof(next_id)));
    assert(strcmp(next_id, "grok-bot") == 0);
    assert(!botbod_ui_active_bot_supports_realtime_voice());

    /* 2. 主页短按 PWR 按键动作仲裁真值表 */
    botbod_voice_session_sm_t sm;
    botbod_vs_reset(&sm, true);

    /* 空闲 + 关麦 -> 拦截 */
    assert(botbod_vs_decide_home_pwr_action(&sm, false, false, true, true, true)
           == BOTBOD_PWR_ACT_NONE);
    /* 空闲 + 在线 + realtime_voice=true -> 短按直接进 voice.session 实时通话 */
    assert(botbod_vs_decide_home_pwr_action(&sm, false, false, true, true, false)
           == BOTBOD_PWR_ACT_OPEN_VOICE_SESSION);
    /* 空闲 + 在线 + realtime_voice=false（旧云端/非实时智能体）-> 保持单回合对话 */
    assert(botbod_vs_decide_home_pwr_action(&sm, false, false, true, false, false)
           == BOTBOD_PWR_ACT_START_TURN);
    /* 空闲 + 离线 + realtime_voice=true -> 保持离线试音单回合 */
    assert(botbod_vs_decide_home_pwr_action(&sm, false, false, false, true, false)
           == BOTBOD_PWR_ACT_START_TURN);
    /* 空闲 + 单回合播报中 -> 保持停声留摘要 */
    assert(botbod_vs_decide_home_pwr_action(&sm, false, true, true, true, false)
           == BOTBOD_PWR_ACT_STOP_TURN_PLAYOUT);
    /* 单回合录音中 -> 结束并提交单回合 */
    assert(botbod_vs_decide_home_pwr_action(&sm, true, false, true, true, false)
           == BOTBOD_PWR_ACT_END_TURN);

    /* 3. 开启 voice.session：OPENING 阶段严禁偷发上行音频，支持取消与伪造 sid 拒收 */
    char sid[BOTBOD_VS_SESSION_ID_MAX] = "";
    assert(botbod_vs_begin_open(&sm, "coze", 1000ULL, sid, sizeof(sid)));
    assert(sm.state == BOTBOD_VS_OPENING && strcmp(sid, "vs-1") == 0);
    assert(botbod_vs_decide_home_pwr_action(&sm, false, false, true, true, false)
           == BOTBOD_PWR_ACT_CLOSE_VOICE_SESSION);
    /* 握手未完成绝不放行上行音频，同时拦截旧单回合/旧会话残留滞后下行音频帧 */
    assert(!botbod_vs_eval_uplink_echo_gate(&sm, false, -100000LL, true, 80, 1020ULL));
    assert(sm.uplink_sent_frames == 0u);
    assert(!botbod_vs_allow_downlink_audio(&sm, 1030ULL));
    assert(sm.rx_dropped_barge_frames == 1u);
    /* 错误 session_id 的 opened 必须忽略 */
    bool was_ack = false;
    assert(!botbod_vs_on_opened(&sm, "vs-wrong", NULL, 16000u, 20u, 1050ULL, &was_ack));
    assert(sm.state == BOTBOD_VS_OPENING);

    /* 收到正确 opened -> 进入 ACTIVE 实时聆听 */
    assert(botbod_vs_on_opened(&sm, sid, NULL, 16000u, 20u, 1100ULL, &was_ack));
    assert(sm.state == BOTBOD_VS_ACTIVE && !was_ack);
    /* ACTIVE + 安静聆听 -> 放行上行，短按 PWR 挂断 */
    assert(botbod_vs_eval_uplink_echo_gate(&sm, false, -100000LL, true, 100, 1120ULL));
    assert(sm.uplink_sent_frames == 1u && !sm.echo_gated_now);
    assert(botbod_vs_decide_home_pwr_action(&sm, false, false, true, true, false)
           == BOTBOD_PWR_ACT_CLOSE_VOICE_SESSION);

    /* 4. 播报期防回声门控 + 精确 280 ms 消散尾窗（严防旧版 speaker_recent 滚雪球双倍成 560 ms） */
    botbod_vs_note_downlink_audio_rx(&sm, 2000ULL);
    assert(sm.echo_gated_now);
    /* AI 播报期间（队列有待播样本 + 持续写 I2S）严格拦截上行，零回声偷跑 */
    assert(!botbod_vs_eval_uplink_echo_gate(&sm, true, 2020LL, true, 100, 2040ULL));
    assert(!botbod_vs_eval_uplink_echo_gate(&sm, true, 2480LL, true, 100, 2500ULL));
    assert(sm.echo_gated_now && sm.echo_gated_frames == 2u && sm.uplink_sent_frames == 1u);
    /* 播报态短按 PWR 仲裁必须是按键瞬时打断，而非挂断 */
    assert(botbod_vs_decide_home_pwr_action(&sm, false, true, true, true, false)
           == BOTBOD_PWR_ACT_BARGE_IN_VOICE_SESSION);

    /* 最后一帧有声音频于 t=2500 写完 I2S 后队列排空：
     * 在 2520..2779 期间反复轮询绝不滚雪球推后截止时间 */
    assert(!botbod_vs_eval_uplink_echo_gate(&sm, false, 2500LL, true, 100, 2520ULL));
    assert(!botbod_vs_eval_uplink_echo_gate(&sm, false, 2500LL, true, 100, 2660ULL));
    assert(!botbod_vs_eval_uplink_echo_gate(&sm, false, 2500LL, true, 100, 2779ULL));
    assert(sm.echo_gated_now && sm.echo_gated_frames == 5u);
    /* t=2780 ms（精确 2500 + 280）尾窗期满 -> 瞬间恢复放行上行，绝不拖延到 560 ms */
    assert(botbod_vs_eval_uplink_echo_gate(&sm, false, 2500LL, true, 100, 2780ULL));
    assert(!sm.echo_gated_now && sm.uplink_sent_frames == 2u);

    /* 扬声器物理静音（关闭或音量=0）时无声学回声，直接放行上行 */
    assert(botbod_vs_eval_uplink_echo_gate(&sm, true, 3000LL, false, 100, 3000ULL));
    assert(botbod_vs_eval_uplink_echo_gate(&sm, true, 3020LL, true, 0, 3020ULL));
    assert(!sm.echo_gated_now && sm.uplink_sent_frames == 4u);

    /* 5. 按键瞬时打断：下行旧帧 TCP 屏障 + 极短 80 ms 上行余音窗 + 快速 ACK/残留旧 I2S 帧抗反推 */
    assert(!botbod_vs_eval_uplink_echo_gate(&sm, true, 4000LL, true, 100, 4000ULL));
    char b_sid[BOTBOD_VS_SESSION_ID_MAX] = "";
    assert(botbod_vs_trigger_local_barge_in(&sm, 4100ULL, b_sid, sizeof(b_sid)));
    assert(strcmp(b_sid, sid) == 0 && sm.awaiting_barge_ack && sm.barge_in_count == 1u);

    /* 在途旧回复音频帧全部被下行屏障精准拦截 */
    uint32_t drop_before_barge = sm.rx_dropped_barge_frames;
    assert(!botbod_vs_allow_downlink_audio(&sm, 4120ULL));
    assert(!botbod_vs_allow_downlink_audio(&sm, 4150ULL));
    assert(sm.rx_dropped_barge_frames == drop_before_barge + 2u);

    /* 模拟局域网极快 RTT（15 ms 即收到 barge_in_acknowledged），
     * 叠加 I2S 阻塞旧帧于 t=4105 写入时间戳：
     * 绝不得因为 awaiting_barge_ack 提前清空而把 80 ms 余音窗拉回 280/560 ms！ */
    assert(botbod_vs_on_opened(&sm, sid, "barge_in_acknowledged", 0u, 0u, 4115ULL, &was_ack));
    assert(was_ack && !sm.awaiting_barge_ack);
    assert(!botbod_vs_eval_uplink_echo_gate(&sm, false, 4105LL, true, 100, 4120ULL));
    assert(!botbod_vs_eval_uplink_echo_gate(&sm, false, 4105LL, true, 100, 4179ULL));
    assert(botbod_vs_eval_uplink_echo_gate(&sm, false, 4105LL, true, 100, 4180ULL));
    assert(!sm.echo_gated_now);

    /* 下行屏障已撤除：新回复到达后立即放行并重新激活 280 ms 正常防回声门控 */
    assert(botbod_vs_allow_downlink_audio(&sm, 4500ULL));
    botbod_vs_note_downlink_audio_rx(&sm, 4500ULL);
    assert(sm.echo_gated_now && sm.downlink_was_active);
    assert(!botbod_vs_eval_uplink_echo_gate(&sm, false, 4500LL, true, 100, 4779ULL));
    assert(botbod_vs_eval_uplink_echo_gate(&sm, false, 4500LL, true, 100, 4780ULL));

    /* 若异常网关不回 barge_in_acknowledged -> 满 1200 ms 兜底自动撤除防永久静音，
     * 同时 80 ms 余音窗仍放行用户抢话 */
    assert(botbod_vs_trigger_local_barge_in(&sm, 5000ULL, b_sid, sizeof(b_sid)));
    assert(!botbod_vs_eval_uplink_echo_gate(&sm, false, 5005LL, true, 100, 5079ULL));
    assert(botbod_vs_eval_uplink_echo_gate(&sm, false, 5005LL, true, 100, 5080ULL));
    assert(!sm.echo_gated_now && sm.awaiting_barge_ack);
    assert(!botbod_vs_allow_downlink_audio(&sm, 6199ULL));
    assert(botbod_vs_allow_downlink_audio(&sm, 6200ULL));
    assert(!sm.awaiting_barge_ack);

    /* 若异常网关不回 ACK 且无下行音频到达，上行门控满 1200 ms 也必须自动释放屏障并恢复门控 */
    assert(botbod_vs_trigger_local_barge_in(&sm, 6300ULL, b_sid, sizeof(b_sid)));
    assert(sm.awaiting_barge_ack);
    assert(botbod_vs_eval_uplink_echo_gate(&sm, false, -100000LL, true, 100, 7499ULL));
    assert(sm.awaiting_barge_ack);
    assert(botbod_vs_eval_uplink_echo_gate(&sm, false, -100000LL, true, 100, 7500ULL));
    assert(!sm.awaiting_barge_ack);
    /* 释放后一旦有队列音频立即恢复 280 ms 正常防回声门控 */
    assert(!botbod_vs_eval_uplink_echo_gate(&sm, true, 7520LL, true, 100, 7520ULL));
    assert(sm.echo_gated_now);

    /* 6. 云端 VAD 打断代次去重、立即置位 echo_gated_now 与 80 ms 余音窗（抗残留旧 I2S 帧反推） */
    assert(botbod_vs_on_upstream_barge_in(&sm, sid, 3u, 8000ULL));
    assert(sm.upstream_barge_count == 1u && sm.last_generation_id == 3u && sm.echo_gated_now);
    /* 重复或倒退代次必须去重忽略 */
    assert(!botbod_vs_on_upstream_barge_in(&sm, sid, 3u, 8010ULL));
    assert(!botbod_vs_on_upstream_barge_in(&sm, sid, 2u, 8020ULL));
    assert(sm.upstream_barge_count == 1u);
    /* 云端打断后即使旧帧于 8005 写完 I2S，也仅需 80 ms 余音窗即可恢复上行 */
    assert(!botbod_vs_eval_uplink_echo_gate(&sm, false, 8005LL, true, 100, 8079ULL));
    assert(botbod_vs_eval_uplink_echo_gate(&sm, false, 8005LL, true, 100, 8080ULL));

    /* 7. 超时保护（5s 握手超时与 30 分钟会话上限）与旧云端协议拒收自动回退 */
    bool was_open_to = false;
    assert(!botbod_vs_check_timeout(&sm, 8080ULL, &was_open_to));
    assert(botbod_vs_check_timeout(&sm, 1100ULL + BOTBOD_VS_MAX_DURATION_MS, &was_open_to));
    assert(!was_open_to);

    char closed_sid[BOTBOD_VS_SESSION_ID_MAX] = "";
    assert(botbod_vs_close(&sm, closed_sid, sizeof(closed_sid)));
    assert(strcmp(closed_sid, "vs-1") == 0 && sm.state == BOTBOD_VS_IDLE);
    assert(!botbod_vs_close(&sm, closed_sid, sizeof(closed_sid)));

    assert(botbod_vs_begin_open(&sm, "coze", 10000ULL, sid, sizeof(sid)));
    assert(strcmp(sid, "vs-2") == 0);
    assert(!botbod_vs_check_timeout(&sm, 14999ULL, &was_open_to));
    assert(botbod_vs_check_timeout(&sm, 15000ULL, &was_open_to) && was_open_to);

    /* 旧云端拒收 voice.session 协议后置位 hub_rejected，下次短按自动回退单回合 */
    assert(botbod_vs_on_remote_closed_or_error(&sm, sid, true, true));
    assert(sm.state == BOTBOD_VS_IDLE && sm.hub_rejected);
    assert(!botbod_vs_can_start(&sm, true, true));
    assert(botbod_vs_decide_home_pwr_action(&sm, false, false, true, true, false)
           == BOTBOD_PWR_ACT_START_TURN);

    /* 重连清 hub_rejected 后恢复支持实时通话 */
    botbod_vs_reset(&sm, true);
    assert(!sm.hub_rejected && botbod_vs_can_start(&sm, true, true));

    printf("PASS: voice.session C11 state machine & echo gate tests\n");
    return 0;
}
""",
        encoding="utf-8",
    )

    exe = tmp_path / "test_voice_session_host"
    cmd = [
        "cc",
        "-std=c11",
        "-O2",
        "-Wall",
        "-Wextra",
        "-Werror",
        "-fsanitize=address,undefined",
        f"-I{ESP32_DIR / 'components' / 'botbod_core' / 'include'}",
        str(ui_core_c),
        str(vs_core_c),
        str(harness_c),
        "-lpthread",
        "-o",
        str(exe),
    ]
    comp = subprocess.run(cmd, capture_output=True, text=True, check=False)
    assert comp.returncode == 0, f"编译 voice.session 主机测试失败:\n{comp.stdout}\n{comp.stderr}"
    run = subprocess.run([str(exe)], capture_output=True, text=True, check=False)
    assert run.returncode == 0, f"运行 voice.session 主机测试失败:\n{run.stdout}\n{run.stderr}"
    assert "PASS: voice.session C11 state machine & echo gate tests" in run.stdout

    # 8. 固件全链路源码接线门控
    net_src = (ESP32_DIR / "main" / "botbod_net_bbp.c").read_text(encoding="utf-8")
    assert '"voice_session"' in net_src
    assert '"realtime_voice"' in net_src
    assert "try_handle_voice_session_frame(" in net_src
    assert "botbod_vs_allow_downlink_audio(" in net_src
    assert "botbod_vs_eval_uplink_echo_gate(" in net_src
    assert "botbod_vs_trigger_local_barge_in(" in net_src
    assert "botbod_net_handle_voice_serial_cmd(" in net_src
    assert "BOTBOD_VOICE_TX_LIVE_BATCH" in net_src
    assert "botbod_board_get_last_speaker_write_ms(" in net_src
    assert "s_arx_has_audio" in net_src
    assert "vs_short_ready" in net_src
    assert "!botbod_app_get_dnd() || botbod_app_get_mood() == 4u || vs_active_now" in net_src
    assert "remote_bot_switch" in net_src
    assert 'strcmp(code, "UNSUPPORTED_PRIMITIVE") == 0' in net_src
    assert "if (proto_unsup)" in net_src
    assert "!botbod_net_is_audio_rx_playing() && !botbod_net_is_voice_session_active()" in net_src
    open_blk = net_src[
        net_src.index("bool botbod_net_open_voice_session(") : net_src.index(
            "bool botbod_net_barge_in_voice_session("
        )
    ]
    assert "stop_audio_playback_for_voice_session(false)" not in open_blk
    assert "botbod_board_clear_speaker_recent();" in open_blk
    decide_start = net_src.index("botbod_pwr_home_action_t botbod_net_decide_home_pwr_action(")
    decide_end = net_src.index("bool botbod_net_open_voice_session(")
    decide_blk = net_src[decide_start:decide_end]
    assert "rx_playing && (rx_has_audio || s_vs_sm.echo_gated_now)" in decide_blk

    app_src = (ESP32_DIR / "main" / "app_main.c").read_text(encoding="utf-8")
    assert "botbod_net_decide_home_pwr_action(" in app_src
    assert "BOTBOD_PWR_ACT_OPEN_VOICE_SESSION" in app_src
    assert "BOTBOD_PWR_ACT_BARGE_IN_VOICE_SESSION" in app_src
    assert "BOTBOD_PWR_ACT_CLOSE_VOICE_SESSION" in app_src
    assert "botbod_net_voice_session_eval_uplink(" in app_src
    assert "botbod_board_audio_drain_rx(" in app_src
    assert "vs_off_home_since_ms" in app_src

    board_src = (ESP32_DIR / "main" / "board_waveshare_s3_175c.c").read_text(encoding="utf-8")
    drain_blk = board_src[board_src.index("int botbod_board_audio_drain_rx(") :]
    assert "mic_ctl_lock();" in drain_blk and "mic_ctl_unlock();" in drain_blk
    assert "update_audio_level(" not in drain_blk, "防回声排空绝不得污染播报对口型音量"
    assert "void botbod_board_clear_speaker_recent(" in board_src
    assert "int64_t botbod_board_get_last_speaker_write_ms(" in board_src

    console_src = (ESP32_DIR / "main" / "botbod_serial_console.c").read_text(encoding="utf-8")
    assert "botbod_net_handle_voice_serial_cmd(" in console_src

    menu_src = (ESP32_DIR / "main" / "botbod_ui_menu.c").read_text(encoding="utf-8")
    assert "botbod_net_is_voice_session_active()" in menu_src
    assert "botbod_net_is_voice_session_echo_gated()" in menu_src

    avatar_src = (ESP32_DIR / "main" / "botbod_bbhd_jpeg.c").read_text(encoding="utf-8")
    assert "botbod_net_is_voice_session_open()" in avatar_src
    assert "botbod_net_is_voice_session_echo_gated()" in avatar_src

    # 9. 端到端契约验证：固件生成的 voice.session 报文 + 40ms PCM 帧与本仓真实网关 100% 互通
    hub_src = str(REPO_ROOT / "hub" / "src")
    sdk_src = str(REPO_ROOT / "adapters" / "_sdk" / "src")
    for p in (hub_src, sdk_src):
        if p not in sys.path:
            sys.path.insert(0, p)

    from botbod_adapter_sdk import (
        BotAdapter,
        CancelAck,
        CancelFinalState,
        DispatchAck,
        DispatchTaskStatus,
        HealthState,
        HealthStatus,
        VoiceCodec,
        VoiceStreamHandle,
    )
    from botbod_hub.config import HubConfig
    from botbod_hub.core.hub_core import HubCore
    from botbod_hub.core.models import AdapterCapabilities, AdapterManifest
    from botbod_hub.gateways.bbp_lite.models import get_bbp_extension_validator
    from botbod_hub.gateways.bbp_lite.translator import BbpLiteTranslator
    from botbod_hub.media.bbp_audio import encode_bbp_audio_frame

    validator = get_bbp_extension_validator()
    fw_open_msg = {
        "version": "1.0",
        "type": "voice.session",
        "id": "vso-2",
        "ts": 1000,
        "seq": 2,
        "payload": {
            "session_id": "vs-1",
            "action": "open",
            "bot_id": "coze-rt",
            "codec": "pcm16le",
            "sample_rate": 16000,
            "frame_ms": 20,
        },
    }
    fw_barge_msg = {
        "version": "1.0",
        "type": "voice.session",
        "id": "vsb-3",
        "ts": 1200,
        "seq": 3,
        "payload": {
            "session_id": "vs-1",
            "action": "barge_in",
            "reason": "button_barge_in",
        },
    }
    fw_close_msg = {
        "version": "1.0",
        "type": "voice.session",
        "id": "vsc-4",
        "ts": 1400,
        "seq": 4,
        "payload": {
            "session_id": "vs-1",
            "action": "close",
            "reason": "user_hangup",
        },
    }
    for env_msg in (fw_open_msg, fw_barge_msg, fw_close_msg):
        errs = list(validator.iter_errors(env_msg))
        assert not errs, f"固件 voice.session 信封未通过 Schema 校验: {errs}"

    class _StubHandle(VoiceStreamHandle):
        def __init__(self, sid: str) -> None:
            super().__init__(
                stream_id=sid,
                session_id=sid,
                active=True,
                codec=VoiceCodec.PCM16LE,
                sample_rate=16000,
            )
            self._rx_chunks: list[bytes] = []
            self._interrupted = 0
            self._closed = False

        async def send_audio(self, data: bytes) -> None:
            self._rx_chunks.append(data)

        async def interrupt(self) -> None:
            self._interrupted += 1

        async def close(self) -> None:
            self._closed = True

    class _StubAdapter(BotAdapter):
        def __init__(self) -> None:
            self.handle: _StubHandle | None = None

        async def health_check(self) -> HealthStatus:
            return HealthStatus(healthy=True, status=HealthState.OK, latency_ms=1.0, detail="ok")

        async def dispatch_turn(self, _turn_ctx):
            return DispatchAck(
                accepted=True,
                task_id="t-1",
                status=DispatchTaskStatus.RUNNING,
                accepted_at_ms=1000,
            )

        async def cancel_task(self, task_id: str) -> CancelAck:
            return CancelAck(
                task_id=task_id,
                cancelled=True,
                final_state=CancelFinalState.CANCELLED,
            )

        async def submit_approval(self, _approval_id: str, _decision):
            raise NotImplementedError

        async def subscribe_events(self, _sink) -> None:
            return None

        async def open_voice_stream(self, session):
            assert session.codec == VoiceCodec.PCM16LE
            self.handle = _StubHandle(session.session_id)
            return self.handle

        async def close(self) -> None:
            return None

    async def _run_e2e() -> None:
        cfg = HubConfig(
            db_path=tmp_path / "e2e_hub.sqlite3",
            audit_ledger_path=tmp_path / "e2e_audit.jsonl",
            plugins_dir=tmp_path / "e2e_empty",
        )
        core = HubCore(cfg)
        await core.startup()
        try:
            adapter = _StubAdapter()
            core.router.register_adapter(
                "coze-rt",
                adapter,
                manifest=AdapterManifest(
                    schema_version="1.0",
                    id="coze-rt",
                    display_name="Coze Realtime",
                    version="0.1.0",
                    maturity="native",
                    compatible_hub=">=0.1.0,<0.2.0",
                    capabilities=AdapterCapabilities(
                        async_task=True,
                        realtime_voice=True,
                        outbound_mcp=False,
                        approval_native=False,
                    ),
                ),
                make_default=True,
            )
            sent_json: list[dict[str, object]] = []
            seq_box = [0]

            def next_seq() -> int:
                seq_box[0] += 1
                return seq_box[0]

            async def send_json(obj: dict[str, object]) -> None:
                sent_json.append(obj)

            async def send_bytes(_raw: bytes) -> None:
                return None

            async def on_reg(_nid: str) -> None:
                return None

            tr = BbpLiteTranslator(
                core=core,
                auth_device_id="bb-175c-test",
                send_json=send_json,
                send_bytes=send_bytes,
                next_seq=next_seq,
                on_registered=on_reg,
            )
            await tr.handle_inbound_envelope(
                {
                    "version": "1.0",
                    "type": "device.manifest",
                    "id": "mf-1",
                    "ts": 900,
                    "seq": 1,
                    "payload": {
                        "node_id": "bb-175c-test",
                        "model_id": "botbod-waveshare-s3-175c",
                        "display_name": "微雪 1.75C 实机",
                        "firmware_version": "0.3.2",
                        "audio": {"codecs": ["pcm16le"], "sample_rates": [16000], "frame_ms": 20},
                        "capabilities": {
                            "buttons": True,
                            "sensors": True,
                            "camera": False,
                            "offline_queue": False,
                            "approval_ack": True,
                            "audio_played_ack": True,
                            "voice_session": True,
                        },
                    },
                }
            )
            await tr.handle_inbound_envelope(fw_open_msg)
            assert sent_json[-1]["type"] == "voice.session"
            assert sent_json[-1]["payload"]["action"] == "opened"
            # 模拟固件 2 帧合包（40ms = 1280 B @ 16kHz PCM16LE）上行二进制帧
            frame_40ms = encode_bbp_audio_frame(
                b"\x10\x00" * 640,
                codec="pcm16le",
                sample_rate_hz=16000,
                channels=1,
                frame_ms=40,
                seq=0,
                timestamp_ms=0,
            )
            await tr.handle_inbound_binary(frame_40ms)
            assert adapter.handle is not None
            assert len(adapter.handle._rx_chunks) == 1
            assert len(adapter.handle._rx_chunks[0]) == 1280

            await tr.handle_inbound_envelope(fw_barge_msg)
            assert sent_json[-1]["type"] == "voice.session"
            assert sent_json[-1]["payload"]["action"] == "opened"
            assert sent_json[-1]["payload"]["reason"] == "barge_in_acknowledged"
            assert adapter.handle._interrupted == 1

            await tr.handle_inbound_envelope(fw_close_msg)
            assert sent_json[-1]["type"] == "voice.session"
            assert sent_json[-1]["payload"]["action"] == "closed"
            assert adapter.handle._closed is True
        finally:
            await core.shutdown()

    asyncio.run(_run_e2e())


def test_http_401_status_and_ws_retry_backoff_host(tmp_path: Path) -> None:
    """ASan/UBSan 验证 HTTP 401/403 不吞没、WSS 退避与刷新冷却策略，及防抢核守卫。"""
    import re

    prov_c = ESP32_DIR / "components" / "botbod_core" / "src" / "botbod_prov_core.c"
    ui_core_c = ESP32_DIR / "components" / "botbod_core" / "src" / "botbod_ui_core.c"
    mdns_c = ESP32_DIR / "components" / "botbod_core" / "src" / "botbod_mdns_core.c"
    portal_c = ESP32_DIR / "components" / "botbod_core" / "src" / "botbod_portal_core.c"
    assert prov_c.is_file() and ui_core_c.is_file()

    harness_c = tmp_path / "test_net_retry_host.c"
    harness_c.write_text(
        r"""
#include "botbod_core.h"
#include <assert.h>
#include <limits.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>

int main(void) {
    /* 1. HTTP 状态码解析：无 WWW-Authenticate/Bearer 挑战头的 401/403 不可吞成 -1 */
    assert(botbod_http_resolve_status(true, true, 200) == 200);
    assert(botbod_http_resolve_status(true, false, 200) == 200);
    assert(botbod_http_resolve_status(false, true, 401) == 401);
    assert(botbod_http_resolve_status(false, true, 403) == 403);
    assert(botbod_http_resolve_status(false, true, 302) == 302);
    assert(botbod_http_resolve_status(false, true, 503) == 503);
    assert(botbod_http_resolve_status(false, true, 599) == 599);
    /* 2xx 若 perform 失败（如正文截断）必须返回 -1，严防误签残缺 JSON */
    assert(botbod_http_resolve_status(false, true, 200) == -1);
    assert(botbod_http_resolve_status(false, true, 204) == -1);
    assert(botbod_http_resolve_status(false, true, 101) == -1);
    /* 响应头未完整接收或越界/连接失败一律返回 -1 */
    assert(botbod_http_resolve_status(false, false, 401) == -1);
    assert(botbod_http_resolve_status(false, false, -1) == -1);
    assert(botbod_http_resolve_status(false, true, 0) == -1);
    assert(botbod_http_resolve_status(true, true, 99) == -1);
    assert(botbod_http_resolve_status(true, true, 600) == -1);

    /* 2. NULL 指针安全 */
    bool forced = true, auth_rej = true;
    botbod_net_retry_init(NULL);
    botbod_net_retry_on_token_pair(NULL, 0, 3600);
    botbod_net_retry_on_pairing_cleared(NULL, true);
    botbod_net_retry_on_wifi_got_ip(NULL);
    botbod_net_retry_on_ws_connected(NULL);
    botbod_net_retry_on_ws_closed(NULL, 0, 401, false, false, 1);
    assert(!botbod_net_retry_should_refresh(NULL, 0, &forced, &auth_rej));
    assert(!forced && !auth_rej);
    assert(botbod_net_retry_on_refresh_result(NULL, 0, 401, false, 0, false, true) ==
           BOTBOD_REFRESH_ACT_NONE);
    assert(!botbod_net_retry_can_connect_ws(NULL, 0));

    /* 3. WSS 401 -> 立即刷新 -> 401 明确失效 -> 清空并停手 */
    botbod_net_retry_t st;
    botbod_net_retry_on_token_pair(&st, 1000ULL, 3600);
    assert(st.token_expires_ms == 3601000ULL);
    assert(botbod_net_retry_can_connect_ws(&st, 1000ULL));
    assert(!botbod_net_retry_should_refresh(&st, 1000ULL, &forced, &auth_rej));

    botbod_net_retry_on_ws_closed(&st, 2000ULL, 401, false, false, 1);
    assert(!botbod_net_retry_can_connect_ws(&st, 2000ULL));
    assert(!botbod_net_retry_can_connect_ws(&st, 100000ULL));
    assert(botbod_net_retry_should_refresh(&st, 2000ULL, &forced, &auth_rej));
    assert(forced && auth_rej);

    botbod_refresh_action_t act =
        botbod_net_retry_on_refresh_result(&st, 2500ULL, 401, false, 0, false, true);
    assert(act == BOTBOD_REFRESH_ACT_CLEAR_AUTH);
    assert(st.auth_stopped);
    assert(!botbod_net_retry_can_connect_ws(&st, 9999999ULL));
    assert(!botbod_net_retry_should_refresh(&st, 9999999ULL, &forced, &auth_rej));

    /* Wi-Fi 闪断恢复绝不解除已明确的 auth_stopped */
    botbod_net_retry_on_wifi_got_ip(&st);
    assert(st.auth_stopped);
    assert(!botbod_net_retry_can_connect_ws(&st, 9999999ULL));

    /* 4. WSS 401 -> 刷新遇 503 瞬时故障 -> 指数退避且 forced 无法穿透冷却，期间禁连 WSS */
    botbod_net_retry_on_token_pair(&st, 1000ULL, 3600);
    botbod_net_retry_on_ws_closed(&st, 5000ULL, 401, false, false, 1);
    const uint64_t expected_ref_delays[] = {
        15000ULL, 30000ULL, 60000ULL, 120000ULL, 300000ULL, 300000ULL,
    };
    uint64_t now = 5000ULL;
    for (size_t i = 0; i < 6; ++i) {
        assert(botbod_net_retry_should_refresh(&st, now, &forced, &auth_rej));
        assert(forced && auth_rej);
        act = botbod_net_retry_on_refresh_result(&st, now, 503, false, 0, false, true);
        assert(act == BOTBOD_REFRESH_ACT_RETRY_BACKOFF);
        assert(!st.auth_stopped);
        /* 冷却期间即便再次收到 401 也不得穿透冷却或放行 WSS */
        botbod_net_retry_on_ws_closed(&st, now + 1000ULL, 401, false, false, (int)(i + 2));
        uint64_t before_due = now + expected_ref_delays[i] - 1ULL;
        assert(!botbod_net_retry_should_refresh(&st, before_due, &forced, &auth_rej));
        assert(!botbod_net_retry_can_connect_ws(&st, before_due));
        now += expected_ref_delays[i];
    }
    /* Wi-Fi 重连后（非 auth_stopped）允许立即重试刷新 */
    botbod_net_retry_on_wifi_got_ip(&st);
    assert(botbod_net_retry_should_refresh(&st, now - 100000ULL, &forced, &auth_rej));
    /* 刷新返回 200 但缺双令牌视为异常退避，不放行 WSS */
    act = botbod_net_retry_on_refresh_result(&st, now, 200, false, 3600, false, true);
    assert(act == BOTBOD_REFRESH_ACT_RETRY_BACKOFF);
    assert(!botbod_net_retry_can_connect_ws(&st, now + 1000ULL));
    /* 刷新成功 200 后立即重置并允许重连 */
    act = botbod_net_retry_on_refresh_result(&st, now + 15000ULL, 200, true, 1800, false, true);
    assert(act == BOTBOD_REFRESH_ACT_UPDATED);
    assert(botbod_net_retry_can_connect_ws(&st, now + 15000ULL));
    assert(st.refresh_backoff_idx == 0u);
    assert(st.ws_backoff_idx == 0u);

    /* 5. 缺少 refresh_token：401 触发应清空停手；例行到期前刷新不误删有效 access_token */
    botbod_net_retry_on_token_pair(&st, 0ULL, 200);
    assert(!botbod_net_retry_should_refresh(&st, 79999ULL, &forced, &auth_rej));
    assert(botbod_net_retry_should_refresh(&st, 80000ULL, &forced, &auth_rej));
    assert(!forced && !auth_rej);
    act = botbod_net_retry_on_refresh_result(&st, 80000ULL, -1, false, 0, true, false);
    assert(act == BOTBOD_REFRESH_ACT_RETRY_BACKOFF);
    assert(!st.auth_stopped);
    assert(botbod_net_retry_can_connect_ws(&st, 80000ULL));
    assert(!botbod_net_retry_should_refresh(&st, 80000ULL + 299999ULL, &forced, &auth_rej));

    botbod_net_retry_on_token_pair(&st, 0ULL, 3600);
    act = botbod_net_retry_on_refresh_result(&st, 1000ULL, -1, false, 0, true, true);
    assert(act == BOTBOD_REFRESH_ACT_CLEAR_AUTH);
    assert(st.auth_stopped);

    /* 6. 普通断网指数退避（2/4/8/15/30/60s 封顶）与闪断/稳定会话区分 */
    botbod_net_retry_on_token_pair(&st, 0ULL, 3600);
    const uint64_t expected_ws_delays[] = {
        2000ULL, 4000ULL, 8000ULL, 15000ULL, 30000ULL, 60000ULL, 60000ULL,
    };
    now = 10000ULL;
    for (size_t i = 0; i < 7; ++i) {
        /* 模拟连上后 1 秒内秒踢（stable_session=false）：退避必须继续攀升 */
        botbod_net_retry_on_ws_connected(&st);
        botbod_net_retry_on_ws_closed(&st, now, 0, false, false, 1);
        assert(!botbod_net_retry_can_connect_ws(&st, now + expected_ws_delays[i] - 1ULL));
        assert(botbod_net_retry_can_connect_ws(&st, now + expected_ws_delays[i]));
        now += expected_ws_delays[i];
    }
    /* 稳定在线 >= 10s 后断开：退避重置为 2000ms */
    botbod_net_retry_on_ws_connected(&st);
    botbod_net_retry_on_ws_closed(&st, now, 0, true, false, 0);
    assert(!botbod_net_retry_can_connect_ws(&st, now + 1999ULL));
    assert(botbod_net_retry_can_connect_ws(&st, now + 2000ULL));
    /* Wi-Fi 断线重连后立即重置退避 */
    botbod_net_retry_on_ws_closed(&st, now + 2000ULL, 0, false, false, 1);
    assert(!botbod_net_retry_can_connect_ws(&st, now + 2000ULL + 100ULL));
    botbod_net_retry_on_wifi_got_ip(&st);
    assert(botbod_net_retry_can_connect_ws(&st, now + 2000ULL + 100ULL));

    /* 7. TTL 极值钳位与 next_wait_ms 调度窗口 */
    botbod_net_retry_on_token_pair(&st, 100ULL, 10);
    assert(st.token_expires_ms == 100ULL + 3600000ULL);
    botbod_net_retry_on_token_pair(&st, 100ULL, INT64_MAX);
    assert(st.token_expires_ms == 100ULL + 86400ULL * 365ULL * 1000ULL);
    botbod_net_retry_on_token_pair(&st, UINT64_MAX - 500ULL, 3600);
    assert(st.token_expires_ms == UINT64_MAX);

    botbod_net_retry_init(&st);
    /* 未配网空闲：SoftAP 关 30s、开 3s；激活退避 60s 不截断 */
    assert(botbod_net_retry_next_wait_ms(&st, 0ULL, true, false, false, 0u, false) == 30000u);
    assert(botbod_net_retry_next_wait_ms(&st, 0ULL, true, false, false, 0u, true) == 3000u);
    assert(botbod_net_retry_next_wait_ms(&st, 0ULL, true, false, false, 60000u, false) == 60000u);
    assert(botbod_net_retry_next_wait_ms(&st, 0ULL, true, false, false, 60000u, true) == 3000u);
    assert(botbod_net_retry_next_wait_ms(&st, 0ULL, true, false, false, 5u, false) == 50u);
    /* 已配网断 Wi-Fi 或鉴权停手：安静 30s */
    st.auth_stopped = true;
    assert(botbod_net_retry_next_wait_ms(&st, 0ULL, true, true, false, 0u, false) == 30000u);
    st.auth_stopped = false;
    assert(botbod_net_retry_next_wait_ms(&st, 0ULL, false, true, false, 0u, false) == 30000u);
    /* 已配网等待 WS 退避 4s */
    botbod_net_retry_on_token_pair(&st, 0ULL, 3600);
    st.ws_next_ms = 4000ULL;
    assert(botbod_net_retry_next_wait_ms(&st, 1000ULL, true, true, false, 0u, false) == 3000u);
    assert(botbod_net_retry_next_wait_ms(&st, 1000ULL, true, true, true, 0u, false) == 30000u);

    /* 7B. 401 刷新 503 冷却期间，迟到的 DISCONNECTED(http=0 或 401) 不得将 ws_next_ms 往回调小 */
    botbod_net_retry_on_token_pair(&st, 1000ULL, 3600);
    botbod_net_retry_on_ws_closed(&st, 2000ULL, 401, false, false, 1);
    act = botbod_net_retry_on_refresh_result(&st, 2500ULL, 503, false, 0, false, true);
    assert(act == BOTBOD_REFRESH_ACT_RETRY_BACKOFF);
    assert(st.ws_next_ms == 17500ULL);
    botbod_net_retry_on_ws_closed(&st, 3000ULL, 0, false, false, 1);
    assert(st.ws_next_ms == 17500ULL);
    assert(!botbod_net_retry_can_connect_ws(&st, 17499ULL));
    botbod_net_retry_on_ws_closed(&st, 3500ULL, 401, false, false, 2);
    assert(st.ws_next_ms == 17500ULL);

    puts("PASS: http 401 status and ws retry backoff host tests");
    return 0;
}
""",
        encoding="utf-8",
    )
    exe = tmp_path / "test_net_retry_host"
    subprocess.run(
        [
            "cc",
            "-std=c11",
            "-Wall",
            "-Wextra",
            "-Werror",
            "-fsanitize=address,undefined",
            "-fno-omit-frame-pointer",
            f"-I{ESP32_DIR / 'components' / 'botbod_core' / 'include'}",
            str(harness_c),
            str(prov_c),
            str(ui_core_c),
            str(mdns_c),
            str(portal_c),
            "-o",
            str(exe),
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    proc = subprocess.run([str(exe)], check=True, capture_output=True, text=True)
    assert "PASS: http 401 status and ws retry backoff host tests" in proc.stdout

    # 8. 源码接线与防抢核优先级守卫
    net_src = (ESP32_DIR / "main" / "botbod_net_bbp.c").read_text(encoding="utf-8")
    assert "botbod_http_resolve_status(" in net_src, "令牌请求须保留完整响应头的 401/403 等状态码"
    assert ".max_authorization_retries = -1" in net_src, "Bearer 端点须禁用内置认证自动重试"
    assert "HTTP_EVENT_ON_HEADERS_COMPLETE" in net_src
    assert ".disable_auto_reconnect = true" in net_src, (
        "WSS 须禁用底层 5 秒盲目重连改由退避状态机托管"
    )
    assert "botbod_net_retry_on_ws_closed(" in net_src
    assert "botbod_net_retry_can_connect_ws(" in net_src
    assert "botbod_net_retry_on_refresh_result(" in net_src
    assert "s_ws_task_handle" in net_src, "动态调整优先级须仅限 websocket_task 自身防止误降发送线程"

    m_net = re.search(r"#define\s+BOTBOD_NET_BBP_TASK_PRIO\s+(\d+)", net_src)
    m_hs = re.search(r"#define\s+BOTBOD_WS_HANDSHAKE_TASK_PRIO\s+(\d+)", net_src)
    m_act = re.search(r"#define\s+BOTBOD_WS_ACTIVE_TASK_PRIO\s+(\d+)", net_src)
    assert m_net and m_hs and m_act
    assert int(m_net.group(1)) < 4, "bb_net_bbp 优先级必须低于 bb_avatar(4) 防 TLS 握手抢核"
    assert int(m_hs.group(1)) < 4, "WSS 握手期优先级必须低于 bb_avatar(4) 防 TLS 握手抢核"
    assert int(m_act.group(1)) >= 6, "WSS 建连后须恢复高优先级保障全双工语音收发"

    # 9. 连接握手防优先级继承粘滞、统计盲区修复与并发安全守卫
    guard_h = (ESP32_DIR / "main" / "botbod_ws_connect_guard.h").read_text(encoding="utf-8")
    assert "xSemaphoreGiveRecursive(lock)" in guard_h
    assert "xSemaphoreTakeRecursive(lock, portMAX_DELAY)" in guard_h
    assert "botbod_ws_connect_unlocked((client)->lock" in guard_h
    cmake_src = (ESP32_DIR / "CMakeLists.txt").read_text(encoding="utf-8")
    assert "espressif__esp_websocket_client" in cmake_src
    assert "botbod_ws_connect_guard.h" in cmake_src
    comp_yml = (ESP32_DIR / "main" / "idf_component.yml").read_text(encoding="utf-8")
    assert 'espressif/esp_websocket_client: "1.2.3"' in comp_yml

    disp_src = (ESP32_DIR / "main" / "botbod_disp.c").read_text(encoding="utf-8")
    assert "dt < 2000000LL" not in disp_src, "显示帧间隔统计不得静默丢弃 >=2 秒冻结尖峰"
    assert "dt < 30000000LL" in disp_src

    assert "s_ws_lifecycle_mutex" in net_src, "WSS 启停生命周期须互斥串行防止 start/destroy 竞态"
    assert "s_token_epoch" in net_src, "令牌刷新须校验凭据代次防止过期响应覆盖新配网"
    assert "s_ws_disconnected_ms" in net_src, "稳定会话时长须以真实断开时刻计算"
    assert "WEBSOCKET_ERROR_TYPE_TCP_TRANSPORT" in net_src, (
        "仅在 TCP_TRANSPORT 错误时读取 errno/tls"
    )
    assert "net_wipe_mem(" in net_src, "栈上敏感令牌缓冲离开作用域前须显式擦除"
    assert net_src.count("botbod_net_retry_on_ws_closed(") >= 4, (
        "URL 非法、init 失败、start 失败与正常断连均须记入退避防止 50ms 紧循环"
    )
    assert "if (ok1 && !ok2)" in net_src and "nvs_erase_key_impl(BOTBOD_NVS_ACCESS_TOK)" in net_src
    assert 'if (!botbod_net_nvs_get_str("bb_active_bot"' in net_src

    # 10. botbod_activate_step 在 set_token_pair 写 NVS 失败时必须退避而非 200ms 紧循环
    act_c = tmp_path / "test_activate_save_fail.c"
    act_c.write_text(
        r"""
#include "botbod_core.h"
#include <assert.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>

static bool s_fail_save = true;
static bool stub_get(const char *k, char *out, size_t cap) {
    if (strcmp(k, "bb_hub_url") == 0) {
        snprintf(out, cap, "https://hub.example.com");
        return true;
    }
    if (strcmp(k, "bb_sdk_tok") == 0) {
        snprintf(out, cap, "bbsdk_0123456789abcdef0123456789abcdef");
        return true;
    }
    out[0] = '\0';
    return false;
}
static bool stub_prov(void) { return false; }
static bool stub_wifi(void) { return true; }
static const char *stub_nid(void) { return "bb-175c-test02"; }
static bool stub_save(const char *a, const char *r, int64_t e) {
    (void)a; (void)r; (void)e;
    return !s_fail_save;
}
static int stub_mint(const char *h, const char *s, const char *d,
                     char *oa, size_t ac, char *or_, size_t rc, int64_t *oe) {
    (void)h; (void)s; (void)d;
    snprintf(oa, ac, "bbdt_acc_ok_12345678");
    snprintf(or_, rc, "bbrt_ref_ok_12345678");
    *oe = 3600;
    return 200;
}
int main(void) {
    botbod_prov_ops_t ops;
    memset(&ops, 0, sizeof(ops));
    ops.nvs_get_str = stub_get;
    ops.is_provisioned = stub_prov;
    ops.wifi_is_connected = stub_wifi;
    ops.node_id = stub_nid;
    ops.set_token_pair = stub_save;
    ops.mint_device_token = stub_mint;
    botbod_prov_early_init();
    botbod_prov_reset_state();
    botbod_prov_set_ops(&ops);

    uint32_t bo = 0u;
    assert(botbod_activate_step(&bo) == BOTBOD_ACT_RETRY_BACKOFF);
    assert(bo == 2000u);
    assert(botbod_activate_step(&bo) == BOTBOD_ACT_RETRY_BACKOFF);
    assert(bo == 4000u);
    s_fail_save = false;
    assert(botbod_activate_step(&bo) == BOTBOD_ACT_MINT_OK);
    puts("PASS: activate set_token_pair failure backoff");
    return 0;
}
""",
        encoding="utf-8",
    )
    act_exe = tmp_path / "test_activate_save_fail"
    subprocess.run(
        [
            "cc",
            "-std=c11",
            "-Wall",
            "-Wextra",
            "-Werror",
            "-fsanitize=address,undefined",
            "-fno-omit-frame-pointer",
            f"-I{ESP32_DIR / 'components' / 'botbod_core' / 'include'}",
            str(act_c),
            str(prov_c),
            str(ui_core_c),
            str(mdns_c),
            str(portal_c),
            "-o",
            str(act_exe),
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    act_proc = subprocess.run([str(act_exe)], check=True, capture_output=True, text=True)
    assert "PASS: activate set_token_pair failure backoff" in act_proc.stdout
