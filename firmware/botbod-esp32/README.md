# BotBod 纯自主 ESP32-S3 原生固件工程（`firmware/botbod-esp32`）

本工程是 BotBod 100% 自主研发的标准 ESP-IDF 6.0.3 原生固件底座，**零外部私有子模块、零链接器 `--wrap` 补丁**，通过统一板级抽象层 `main/board_hal.h` 支持多款 ESP32-S3 终端，首发完整落地标杆硬件 **微雪 Waveshare ESP32-S3-Touch-AMOLED-1.75C**（`botbod-waveshare-s3-175c`）。

## 核心能力架构

- **协议核全端共用**：直接挂载本仓零堆分配 C99 协议核 `firmware/bbp-lite-4g/`（`components/bbp_lite`），通过标准 TLS/WSS 直连自托管中枢 `/ws/bbp-lite/v1`。
- **自主视觉与 30 FPS 引擎**：内置 `components/botbod_bbhd`（`BBHD01` 466×466 视网膜超清热区渲染引擎 + `BBPIX01` 零外部依赖像素形象解码器），支持 466×466 AMOLED 圆屏 30 FPS 丝滑显示。
- **四合一串口配网与免蓝牙自激活**：内置 `components/botbod_core` 与 USB-Serial-JTAG 控制台，100% 兼容网页烧录台 `>version`、`>status`、`>wifi.ssid=`、`>wifi.pass=`、`>botbod_hub=`、`>botbod_token=`、`>wifi.connect` 指令，连网后自动调用 `/device_token/mint` 换取 `bbdt_` 令牌并建立长连接。
- **圆屏物理审批与防变砖红线**：支持 4 项审批队列、TTL 超时故障闭锁、实体按键（BOOT 允许 / PWR 拒绝）双边沿防粘连抢占，分区表严守 `[0x11000, 0x1D000)` NVS 禁写保护与双 4 MB OTA 回滚槽。

## 一键交叉编译与网页烧录打包

```bash
chmod +x firmware/botbod-esp32/scripts/build_waveshare_175c.sh
./firmware/botbod-esp32/scripts/build_waveshare_175c.sh --pack-web
```

编译产物位于 `firmware/botbod-esp32/build/waveshare-s3-175c/`，网页一键刷机包导出至 `web/firmware/botbod-waveshare-s3-175c/`。
