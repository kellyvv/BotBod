# 硬件板卡选型、纯自主原生固件编译与安全烧录指南

> 语言：**简体中文** | [English](en/board-flashing.md)

## 一、纯自主硬件生态全景索引

根据 [ADR-0005 全面自主化演进](../adr/ADR-0005-full-autonomy-strip-muse.md)，BotBod 已全面迁移至 100% 纯自主嵌入式工程与网页烧录体系，零外部专有子模块、零链接器符号拦截：

- **网页直刷板卡清单（`web/boards.json`）**：共登记 **24 款**纯自主 `botbod-*` 与品牌中立开发板定义，首位标杆硬件为微雪电子 **Waveshare ESP32-S3-Touch-AMOLED-1.75C**（板卡标识 `botbod-waveshare-s3-175c`，USB VID/PID `303a:1001`），覆盖圆屏、方屏、桌面语音盒、墨水屏及带 CH342 串口限速配置的便携设备。
- **纯自主 ESP32 原生固件（`firmware/botbod-esp32/`）**：基于标准原生 ESP-IDF `6.0.3` 工程与统一板级抽象层 `main/board_hal.h` 构建，版本号由根目录 `version.txt` 管理（当前 `0.3.2`），直接挂载本仓零堆分配 C99 协议核 `firmware/bbp-lite-4g/`。
- **独立 Zephyr 超低功耗蓝牙挂件（`firmware/botbod-zephyr/`）**：纯 C99 零堆分配自主工程，完整实现 `BBP-BLE/1.0` 空口规范，版本号位于 `version.txt`（当前 `1.0.0`），配套手机/树莓派伴侣中继核 `companion/`。
- **4G Cat.1 轻终端协议核与视觉资产管线**：`firmware/bbp-lite-4g/` 提供无堆分配 `BBP-Lite/1.0` 纯 C99 协议核与断网防丢队列；`firmware/assets/` 提供零依赖纯 Python `BBPIX01`（`dist/botbod_{idle,64,96}.bbpix`）与 `BBHD01` 466×466 视网膜热区包（`dist/starling_fluff_466.bbhd`）。

## 二、纯自主 ESP32 原生固件工程（`firmware/botbod-esp32/`）

### 1. 工程模块布局

```text
firmware/botbod-esp32/
├── CMakeLists.txt                   # 标准原生 ESP-IDF 顶层工程（零外部私有子模块）
├── version.txt                      # 固件独立版本号（当前 0.3.2）
├── partitions.csv                   # 0x10000 分区表基址、48 KiB NVS 保护区与双 4 MB OTA 槽
├── sdkconfig.defaults               # ESP32-S3 32 MB Flash、8 MB 八线 PSRAM 与安全默认项
├── main/
│   ├── board_hal.h                  # 统一板级硬件抽象接口（屏幕、按键、音频、亮度）
│   ├── board_waveshare_s3_175c.c    # 微雪 1.75C 首发标杆板级驱动实现
│   ├── app_main.c                   # 30 FPS LVGL 9 场景、视觉资产解析与按键审批主循环
│   ├── botbod_net_bbp.c             # Wi-Fi 连网、/device_token/mint 自激活与 BBP-Lite/1.0 WSS 客户端
│   └── botbod_serial_console.c      # 原生 USB-Serial-JTAG 串口四合一配网控制台
├── components/
│   ├── bbp_lite/                    # 直接挂载仓内 firmware/bbp-lite-4g/ 零堆 C99 协议核
│   ├── botbod_bbhd/                 # 466×466 视网膜热区引擎 botbod_bbhd_engine 与 BBPIX01 解码器 botbod_bbpix
│   └── botbod_core/                 # 纯 C99 串口配网自激活与 466×466 圆屏三态审批状态机
└── scripts/
    └── build_waveshare_175c.sh      # 一键交叉编译与网页刷机清单打包脚本
```

### 2. 安全与合规默认配置（`sdkconfig.defaults`）

- **分区与防变砖**：`CONFIG_PARTITION_TABLE_OFFSET=0x10000`、`CONFIG_BOOTLOADER_APP_ROLLBACK_ENABLE=y`，严格保留双 4 MB OTA 回滚槽与 `[0x11000, 0x1D000)` NVS 保护区；
- **安全传输默认项**：`CONFIG_MBEDTLS_CERTIFICATE_BUNDLE=y`、`CONFIG_ESP_TLS_INSECURE=n`、`CONFIG_ESP_HTTP_CLIENT_ENABLE_HTTPS=y`；
- **离线唤醒词默认关闭**：`# CONFIG_BOTBOD_WAKEWORD_ENABLE is not set`，严禁在构建中引入或启用第三方品牌唤醒词模型；
- **生产安全启动密钥红线**：发布签名构建必须使用开发者独立生成的安全启动私钥，严禁使用任何公开开发测试密钥（由 `scripts/check_compliance.py` 双 SHA-256 指纹强制门控）。

### 3. 主机侧单元测试与扩展新板卡

运行原生固件核心逻辑主机侧测试（含 `botbod_core`、`botbod_bbhd` 与 `botbod_bbpix` 边界测试）：

```bash
.venv/bin/pytest firmware/botbod-esp32 -v
```

新增其他 ESP32-S3 开发板时，只需在 `firmware/botbod-esp32/main/` 新增实现 `board_hal.h` 的板级文件，并在 `web/boards.json` 以 `botbod-*` 或中性板卡标识登记即可。

## 三、纯自主 Zephyr 超低功耗蓝牙挂件（`firmware/botbod-zephyr/`）

1. **协议与状态机**：零堆分配实现 `spec/bbp-ble/v1/` 全部 10 种帧类型与 7 种手势，支持 30 ms 软件按键消抖、待审批态短按放行/长按拒绝与 TTL 超时故障闭锁、双按切智能体、未认证前隐匿离线录音段数及 `queue_ack` 确认后安全释放。
2. **主机侧验证与嵌入式静态安全扫描**：
   ```bash
   # 双编译器 + ASan/UBSan + bbp_ble_frames.json 跨语言逐字节对拍 + 静态扫描
   .venv/bin/pytest firmware/botbod-zephyr -v

   # 单独执行嵌入式 C 静态安全扫描（拦截日志泄密与非全词串口匹配）
   .venv/bin/python firmware/botbod-zephyr/scripts/check_firmware_safety.py \
     firmware/botbod-zephyr --strict-layout --format json
   ```
3. **目标板交叉编译与烧录**：
   - 使用标准 Zephyr 工具链执行 `west build --sysbuild` 编译与 `pyocd flash -t nrf54l` 烧录；
   - 配套的户外手机/树莓派伴侣中继核位于 `companion/`，运行 `.venv/bin/pytest companion -v` 可完成 `BBP-BLE/1.0 ↔ BBP-Lite/1.0` 全流程离线验证。

## 四、保留配网的分段烧录与防变砖红线

无论是使用 `web/` 网页一键烧录台还是命令行 `esptool`，均必须严格遵守以下安全规则（与 `web/make_manifest.py`、`web/manifest-validator.js`、`web/flasher-hooks.js`、`web/paced-serial.js` 保持一致）：

1. **严禁合并整片覆盖，强制跳过 NVS 分区**：
   - `web/make_manifest.py` 从 ESP-IDF 构建目录读取 `flasher_args.json`，按真实十六进制偏移逐分区生成镜像与 `manifest.json`；
   - 前后端校验器共同硬拦截起始偏移 `0x0` 的合并整片镜像，并拦截任何落入或跨越默认受保护区间 `[0x9000, 0xf000)` 与板级实际 NVS 分区（如微雪 1.75C `[0x11000, 0x1D000)`）的分片，确保固件升级后完整保留用户的 Wi-Fi 凭据与设备访问令牌。
2. **Flash 容量前置校验与 CH342 串口限速写**：
   - 网页烧录台在擦写前自动校验实机 Flash 容量不低于 `min_flash_bytes`，容量不足立即终止并跳过擦除；
   - 对搭载 CH342 无硬件流控串口芯片的板卡（如 `web/boards.json` 中 `botbod-sensecap-watcher` 声明 `pacing: { chunk: 32, factor: 2 }`），自动启用分片限速写入，避免高波特率丢包。
3. **写后 MD5 校验、芯片差异化复位与版本核对**：
   - 命令行烧录在写入阶段必须附带 `--after no-reset`，确认全部区段均输出 `Hash of data verified`；
   - 校验通过后，**ESP32-S3 系列芯片必须执行 `watchdog-reset`** 触发干净冷启（避免误回落 ROM 下载模式或触发启动异常计数），其余系列执行 `hard-reset`；
   - 重启完成后，串口以 `115200` 波特率（保持 `DTR=false, RTS=false`）发送 `>version` 与 `>status` 核对版本号和 `protocol: "bbp_lite"`，随后经网页配网台或串口写入自托管中枢地址与 `bbsdk_` 配网令牌。

## 五、微雪 1.75C 专项一键编译与首台真机验收

针对首发标杆硬件微雪电子 Waveshare ESP32-S3-Touch-AMOLED-1.75C（`botbod-waveshare-s3-175c`），仓库提供一键交叉编译与网页刷机包打包脚本（需要本机安装 ESP-IDF `>= 6.0.3` 并设置 `IDF_PATH`，或置于 `$HOME/esp/esp-idf-v6.0.3`）：

```bash
./firmware/botbod-esp32/scripts/build_waveshare_175c.sh --pack-web
```

- 隔离构建产物输出至受版本控制忽略的目录 `firmware/botbod-esp32/build/waveshare-s3-175c/`；
- `--pack-web` 会自动调用 `web/make_manifest.py` 完成 NVS 禁区强校验，并将逐分区镜像与清单导出至 `web/firmware/botbod-waveshare-s3-175c/`；
- 真实分区刷写偏移依次为 `0x0`（引导程序）、`0x10000`（分区表）、`0x1D000`（OTA 启动槽数据）与 `0x20000`（主应用槽 `ota_0`），完整避开 `[0x9000, 0xf000)` 与微雪实际 NVS 分区 `[0x11000, 0x1D000)`。

完整的命令行刷机命令、四合一串口配网回执、466×466 圆屏审批仲裁与 6 项真机闭环验收标准请查阅：[微雪 1.75C 首台真机上电烧录与 6 项闭环验收指南](waveshare-175c-hardware-acceptance.md)。
