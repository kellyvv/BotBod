# BotBod 立创·黄山派（SF32LB52-ULP）纯自主 60 FPS 原生固件

本目录是面向 **立创·黄山派（SF32LB52-ULP / `sf32lb52-lchspi-ulp`）** 的纯自主开源嵌入式固件工程（Apache-2.0），基于官方 `OpenSiFli/SiFli-SDK`（RT-Thread）构建。

## 一、硬件与 16 MB Flash 分区布局

- **主控与存储**：思澈 `SF32LB525UC6`（Cortex-M33 大核 240 MHz + 小核 24 MHz）、16 MB XIP QSPI-NOR Flash、8 MB 144 MHz OPI-PSRAM。
- **显示与触控**：1.85 英寸 **390 × 450** QSPI AMOLED（CO5300 + 硬件 TE 垂直同步 + EPIC 2.5D 硬件 GPU 合成 + 双显存异步 DMA 推屏），电容触控 **FT6146**（`i2c1`，`PA33`/`PA37`）。
- **传感与按键**：六轴 IMU **LSM6DS3TR-C**（独立 `i2c3`，`PA40`/`PA39`，地址 `0x6A`，支持 180°/360° 翻转二段彩蛋），电源键 `KEY1`（`PA34`）与功能键 `KEY2`（`PA43`）。
- **自定义 16 MB Flash 布局**（见 [ptab.json](project/sf32lb52-lchspi-ulp_hcpu/ptab.json)）：
  - `0x12000000`（32 KB）：`FLASH_TABLE`（`ftab`）
  - `0x12010000`（64 KB）：`FLASH_BOOT_LOADER`（`bootloader`）
  - `0x12020000`（3.875 MB）：`HCPU_FLASH_CODE`（`main` 主程序）
  - `0x12400000`（11.75 MB）：`BOTBOD_MEDIA_REGION`（全量 XIP 零拷贝只读 `BBDV01` 388×388 60 FPS 角色媒体流）
  - `0x12FC0000` / `0x12FC4000`（各 16 KB）：KVDB 持久化区

## 二、快速编译与真机烧录（macOS / Linux）

前置条件：已安装 `OpenSiFli/SiFli-SDK`（默认路径 `$HOME/OpenSiFli/SiFli-SDK`，可通过 `SIFLI_SDK_DIR` 覆盖）与 `sftool`。

```bash
# 1. 仅编译固件
bash firmware/botbod-sf32/scripts/build_and_flash_lchspi.sh

# 2. 编译并一键烧录固件 + 388P 60 FPS 角色媒体流至立创·黄山派
bash firmware/botbod-sf32/scripts/build_and_flash_lchspi.sh \
  --flash --media var/sf32/starling_fluff_388.bbdv
```

## 三、交互手势、按键与串口验收（1000000 波特率）

- **单击屏幕 / 短按 KEY2**：触发四段互动连招（唤醒 → 工作 → 创作 → 欢呼），连续快点触发 8 帧物理隔离双槽实时叠化与指尖波纹。
- **左右横滑 / 长按屏幕 / 长按 KEY2**：开启或关闭全态自动演示模式。
- **右侧边缘上下滑动**：实时无级调节屏幕亮度（10%～100%）。
- **短按 KEY1（PA34）**：切换息屏休眠与亮屏唤醒（息屏首触不穿透误触发主页连招）。
- **180° 倒置或 360° 整圈翻转**：触发六轴 IMU 双重实证二段彩蛋（甩耳回神 → 星光纵跃）。
- **串口 MSH 命令**（1000000 8N1）：
  - `botbod status`：输出帧率、解码耗时、推屏耗时、IMU 姿态与媒体状态 JSON；
  - `botbod tap` / `botbod flip` / `botbod demo [on|off]` / `botbod bright <10..100>` / `botbod bench [sec]`。

## 四、主机侧验证

```bash
.venv/bin/pytest firmware/botbod-sf32 -v
```
