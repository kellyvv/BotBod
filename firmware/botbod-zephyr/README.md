# BotBod 自主超低功耗蓝牙挂件固件（Zephyr 独立工程）

本目录是 **BotBod** 完全独立自主的 Zephyr 超低功耗蓝牙挂件固件工程，严格实现 `spec/bbp-ble/v1/`（**BBP-BLE/1.0**）协议规范，不依赖任何第三方私有蓝牙固件库。

## 一、目录结构

```text
firmware/botbod-zephyr/
├── CMakeLists.txt                # 独立 Zephyr 应用构建配置
├── Kconfig                       # 挂件状态机、按键消抖、审批超时与离线缓冲配置
├── prj.conf                      # BLE 外设、MTU 247 与堆栈保护默认配置
├── version.txt                   # 固件版本号（1.0.0）
├── README.md                     # 本工程说明文档
├── include/
│   ├── botbod_ble_proto.h        # 纯 C99 BBP-BLE/1.0 4 字节网络序帧编解码声明
│   └── botbod_zephyr_app.h       # 挂件应用状态机、离线环形缓冲与 GATT 回调抽象
├── src/
│   ├── botbod_ble_proto.c        # 零堆分配 BBP-BLE/1.0 协议编解码与纯 C99 认证/加密原语实现
│   ├── botbod_zephyr_app.c       # 双向认证、会话加密、按键消抖、审批拦截与离线真实音频存储回放
│   └── main.c                    # Zephyr BLE GATT 服务注册（bb010001-...）与应用主循环入口
├── scripts/
│   └── check_firmware_safety.py  # 通用嵌入式 C 静态安全扫描器
└── tests/
    ├── Makefile                  # 主机侧纯 C99 单元测试一键构建脚本
    ├── test_botbod_host.c        # 状态机边界测试与测试向量跨语言对拍驱动
    └── test_botbod_zephyr.py     # pytest 自动化测试套件（双编译器 + ASan/UBSan + 向量对拍 + 静态扫描）
```

## 二、核心能力与安全基线

1. **BBP-BLE/1.0 零堆分配编解码（`botbod_ble_proto.c`）**：
   - 严格按照 `struct.pack(">2sBB", b"BB", version_type, flags)` 对齐 4 字节网络序帧头；
   - 支持全部 10 种帧类型（`ping`、`status`、`auth_challenge`、`auth_proof`、`gesture`、`approval_prompt`、`audio_chunk`、`queue_ack`、`bot_switch`、`error`）及 7 种手势枚举；
   - 强制拦截非法魔数、非 1 版本号、保留标志位非零及超限载荷（上限 `240` 字节，适配 ATT MTU 247）。
2. **自主超低功耗挂件状态机（`botbod_zephyr_app.c`）**：
   - **按键防伪造与软件消抖**：发布态下非真实引脚中断且未授权注入一律屏蔽，过滤短于 30 ms 的机械触点抖动；
   - **三态审批拦截与超时闭锁**：待审批态短按放行、长按拒绝；一旦超出 `ttl_seconds` 自动执行故障闭锁拒绝，绝不放行过期审批；
   - **双按切智能体与推键对讲**：待机态双按循环切换激活的云端智能体，长按进入推键对讲（在线直发音频分片，离线自动入本地环形缓冲）；
   - **离线音频段环形缓冲防丢**：未认证前对外隐匿真实段数并拒绝清理，仅当已认证伴侣下发序号匹配的 `queue_ack` 才安全释放对应段；
   - **受控调试串口全词白名单与冷启复位门控**：串口调试词仅允许 `strcmp` 全词精确匹配且具备空指针/`len == 1` 零越界防护；冷启长按复位默认禁止。
3. **嵌入式 C 静态安全扫描器（`scripts/check_firmware_safety.py`）**：
   - 全面扫描 `LOG_HEXDUMP_*`、`%*ph`、带标志符/动态宽度/数组下标/指针算术的敏感变量格式化日志泄露；
   - 全文件扫描串口命令比较函数，拦截前缀/子串匹配及未登记白名单命令；
   - 拦截 CMake 中危险的警告静默或原型降级编译标志。

## 三、主机侧验证命令

```bash
# 运行完整自动化测试套件（gcc/clang + ASan/UBSan + bbp_ble_frames.json 跨语言逐字节对拍 + 静态扫描）
.venv/bin/pytest firmware/botbod-zephyr -v

# 单独执行静态安全扫描
.venv/bin/python firmware/botbod-zephyr/scripts/check_firmware_safety.py firmware/botbod-zephyr --strict-layout --format json

# 单独通过 Makefile 编译并运行 C 单元测试
make -C firmware/botbod-zephyr/tests test
```
