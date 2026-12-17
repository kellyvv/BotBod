# 微雪 1.75C 首台真机上电烧录与 6 项闭环验收指南

本手册面向 BotBod 首款标杆硬件微雪电子 Waveshare ESP32-S3-Touch-AMOLED-1.75C（纯自主板卡标识 `botbod-waveshare-s3-175c`，原生固件工程 `firmware/botbod-esp32/`），规范从交叉编译打包、安全逐分区烧录、四合一串口配网免蓝牙自激活到 466×466 圆屏交互、物理审批与审计防篡改的完整首台真机验收流程。

---

## 一、硬件规格与自托管中枢部署边界

### 1.1 目标硬件与原生固件关键参数

| 项目 | 规格与实盘约定 |
|---|---|
| 主控与存储 | ESP32-S3，32 MB Flash，8 MB 八线 PSRAM（80 MHz），240 MHz 主频 |
| 显示与安全可视区 | 466×466 圆形电容触摸 AMOLED 屏（圆形安全可视区直径 446 px，居中正方形安全区 315×315 px） |
| 物理按键分工 | 上方 **PWR** 键：主页常规态**点按一下开始持续监听，再按一下结束并提交**（非主页短按安全停录并返回），审批弹窗期间抢占为**拒绝**（同批双键冲突默认拒绝）；下方 **BOOT** 键：常规态短按循环切换活跃智能体，审批弹窗期间抢占为**允许**；另设独立关麦开关（与麦克风增益分离） |
| USB 串口控制台 | 原生 USB-Serial-JTAG（VID/PID：`303a:1001`），波特率 `115200`，指令行以 `\n` 或 `\r\n` 结束 |
| 固件工程与协议 | 原生 ESP-IDF `>= 6.0.3` 工程 `firmware/botbod-esp32/`（版本号 `0.3.2`），直连自托管中枢 `BBP-Lite/1.0`（`/ws/bbp-lite/v1`） |

### 1.2 自托管中枢网络与 TLS 边界

- **生产推荐 HTTPS/WSS 443 端口**：建议通过标准 `443` 端口 HTTPS/WSS 反向代理统一对外暴露 `/device_token/mint`、`/device_token/refresh`、`/device/bots` 与 `/ws/bbp-lite/v1`（示例占位地址：`https://hub.botbod.invalid`），原生固件已默认启用 `CONFIG_MBEDTLS_CERTIFICATE_BUNDLE=y` 与 `CONFIG_ESP_TLS_INSECURE=n` 验证服务端证书链。
- **内网开发联调自由端口支持**：相较早期受限于上游写死 443 端口的旧封装，纯自主原生固件的 `botbod_normalize_hub_url()` 与 `botbod_build_bbp_ws_url()` 同时支持 `https://` 与内网联调 `http://` 及显式自定义端口（如 `http://192.168.1.10:8080`），并自动派生对应的 `wss://<host[:port]>/ws/bbp-lite/v1` 或 `ws://<host[:port]>/ws/bbp-lite/v1` 通道地址。

---

## 二、编译前置条件与分区安全布局

### 2.1 一键交叉编译与网页刷机包导出

仓库随仓提供经原生 ESP-IDF `>= 6.0.3` 交叉编译产出的微雪 1.75C 逐分区刷机镜像（`web/firmware/botbod-waveshare-s3-175c/`），绝不包含 `0x0` 合并全片镜像或伪造占位包。若修改固件源码后需要重新编译与刷新网页刷机包，请在安装有原生 ESP-IDF `>= 6.0.3`（设置 `IDF_PATH` 或位于 `$HOME/esp/esp-idf-v6.0.3`）的构建机仓库根目录执行：

```bash
./firmware/botbod-esp32/scripts/build_waveshare_175c.sh --pack-web
```

- 隔离编译产物输出至受版本控制忽略的目录：`firmware/botbod-esp32/build/waveshare-s3-175c/`（含 `flasher_args.json`、`bootloader/bootloader.bin`、`partition_table/partition-table.bin`、`ota_data_initial.bin`、`botbod-esp32.bin`）。
- `--pack-web` 参数自动调用 `web/make_manifest.py` 执行 NVS 禁区校验，并将逐分区镜像与清单导出至 `web/firmware/botbod-waveshare-s3-175c/`（满足 `new_install_improv_wait_time === 0` 且 `builds[0].chipFamily === "ESP32-S3"`）。

### 2.2 微雪 1.75C 真实分区偏移与 NVS 保护红线

依据 `firmware/botbod-esp32/partitions.csv`，分区表基址固定为 `0x10000`（而非默认 `0x8000`），真实闪存分区与保护禁区布局如下：

| 闪存偏移 / 区间 | 内容 / 分区用途 | 烧录策略与红线 |
|---|---|---|
| `0x0` | `bootloader.bin`（二级引导程序） | 逐片写入，带精确长度界定 |
| `[0x9000, 0xf000)` | 通用固件默认 NVS 保护区间 | **严禁跨区覆盖**，由清单校验器硬拦截 |
| `0x10000` | `partition-table.bin`（`partitions.csv` 编译产物） | 逐片写入 |
| `[0x11000, 0x1D000)` | 微雪 1.75C 实际 `nvs` 非易失存储分区（48 KiB） | **绝对禁写区**，保存 Wi-Fi 凭据、`bbsdk_` 配网令牌与 `bbdt_`/`bbrt_` 凭证 |
| `0x1D000` | `ota_data_initial.bin`（OTA 启动槽指针，8 KiB） | 逐片写入 |
| `0x20000` | `botbod-esp32.bin`（主应用槽 `ota_0`，4 MiB） | 逐片写入 |
| `0x420000` | 备份应用槽 `ota_1`（4 MiB） | 保留供双槽 OTA 安全回滚 |
| `0x820000` / `0xA20000` | `bb_storage`（2 MiB）/ `bb_offline`（2 MiB）LittleFS 分区 | 保留供端侧资产与离线缓冲存储 |

**安全铁律**：严禁生成或烧录起始偏移为 `0x0` 的合并整片镜像；严禁在刷写阶段向 `[0x9000, 0xf000)` 或 `[0x11000, 0x1D000)` 写入任何数据。

---

## 三、首台真机 6 项闭环验收标准流程

开始前，使用 USB Type-C 数据线将微雪 1.75C 连接至操作主机，确认枚举出串口节点（macOS 通常为 `/dev/cu.usbmodem*`，Linux 通常为 `/dev/ttyACM*`）。

### 第 1 项：逐分区烧录与 NVS 零破坏复核

1. **操作步骤**：
   - **方式 A（网页一键烧录台，推荐）**：
     ```bash
     python3 -m http.server 8000 --bind 127.0.0.1 --directory web
     ```
     使用桌面端 Chrome 或 Edge 打开 `http://127.0.0.1:8000`，选择首位标杆板卡 **Waveshare ESP32-S3-Touch-AMOLED-1.75C**（`botbod-waveshare-s3-175c`），点击安装并授权 `303a:1001` 串口。
   - **方式 B（命令行逐分区烧录，严格对齐安全复位规则）**：
     ```bash
     BUILD_DIR="firmware/botbod-esp32/build/waveshare-s3-175c"
     PORT="/dev/cu.usbmodem1101"  # 请替换为实测串口设备节点

     # 1. 烧录四个独立分片，写入期间禁用自动复位以便校验每段 MD5
     python3 -m esptool --chip esp32s3 -p "$PORT" -b 460800 \
       --before default-reset --after no-reset write-flash \
       0x0     "$BUILD_DIR/bootloader/bootloader.bin" \
       0x10000 "$BUILD_DIR/partition_table/partition-table.bin" \
       0x1D000 "$BUILD_DIR/ota_data_initial.bin" \
       0x20000 "$BUILD_DIR/botbod-esp32.bin"

     # 2. 全部区段校验 "Hash of data verified" 后，对 ESP32-S3 执行 watchdog-reset 冷启动
     python3 -m esptool --chip esp32s3 -p "$PORT" -b 460800 \
       --before no-reset --after watchdog-reset read-mac
     ```
2. **版本与状态核验命令**：
   以 `115200` 波特率打开串口（保持 `DTR=false, RTS=false` 避免误复位），依次发送 `>version\n` 与 `>status\n`（若为二次升级，同时核查旧 NVS 配网键值是否保留）。
3. **期望串口回执**：
   - `esptool` 日志中全部 4 个区段均返回 `Hash of data verified`，无整包覆盖错误；
   - `>version` 返回 `@version 0.3.2`（与 `firmware/botbod-esp32/version.txt` 一致）；
   - `>status` 返回带 `device` 嵌套对象及 `mic_muted` 字段的合法 JSON：`@status {"node_id":"bb-175c-...","board":"botbod-waveshare-s3-175c","protocol":"bbp_lite","wifi":...,"ws":...,"provisioned":...,"hub":"...","active_bot":"...","avatar_pack":"starling-fluff","outfit_id":"default","dnd":false,"mic_muted":false,"lang":"zh","device":{"brightness":80,"sleep":300,"volume":75,"speaker":true,"mic_gain":24}}`；
   - 若本机此前已写入 NVS 键值，重刷后既有 Wi-Fi 或配网配置完好未清空。
4. **圆屏现象**：
   - 设备通过看门狗复位平滑冷启，AMOLED 圆屏点亮，不卡死在 ROM 下载模式，启动保护不误记异常重启。
5. **通过判定标准**：
   - 4 个分片偏移与 MD5 校验全部通过，`>version` 与 `>status` 回执精确匹配，NVS 分区零擦除。

---

### 第 2 项：四合一串口极速配网与免蓝牙自激活

1. **操作步骤**：
   - 确保自托管 BotBod 中枢已启动并在管理台签发一枚 `bbsdk_` 开头的自主设备配网令牌；
   - 可直接在网页烧录台的配网面板填入无线网名称、口令、中枢地址（如 `https://hub.botbod.invalid`）与 `bbsdk_...` 令牌一键下发；或经串口依次按行发送：
     ```text
     >wifi.ssid=<你的Wi-Fi名称>
     >wifi.pass=<你的Wi-Fi口令>
     >botbod_hub=https://hub.botbod.invalid
     >botbod_token=bbsdk_<你的设备配网令牌>
     >wifi.connect
     ```
2. **期望串口回执**：
   - 五条指令即时按序返回：
     ```text
     @wifi.ssid ok
     @wifi.pass ok
     @botbod_hub ok
     @botbod_token ok
     @wifi.connect ok
     ```
   - 串口日志严禁打印口令或令牌明文；激活日志仅输出长度与 SHA-256 前缀指纹，形如 `自激活 /device_token/mint 状态=200 (token_len=..., fp=...)`；
   - Wi-Fi 连网后，后台任务自动请求 `POST /device_token/mint` 换取 `bbdt_...` / `bbrt_...` 落盘 NVS，随后自动发起 `BBP-Lite/1.0` WebSocket 长连接至 `/ws/bbp-lite/v1`，建连即打印 `已发送 BBP-Lite/1.0 device.manifest (bb-175c-...)`。
3. **圆屏现象**：
   - 主屏状态稳定刷新，不卡顿不黑屏，中枢控制台在线设备列表中立即显示该 `bb-175c-*` 设备与完整圆屏/音频能力矩阵。
4. **通过判定标准**：
   - 全程无需蓝牙配对，单条串口回执即时返回，日志无明文凭据泄露，设备成功换取自主令牌并完成 `device.manifest` 在线注册。

---

### 第 3 项：466×466 超清 `BBHD01` / `BBPIX01` 渲染、完整本机圆屏设置中心与五大串口调参

1. **操作步骤**：
   - 核查设备冷启动日志中内嵌视觉资产 `starling_fluff_466_jpg.bbhd`（`BBHD01` 466×466 视网膜超清星椋鸟）与 `botbod_idle.bbpix`（`BBPIX01` 自主像素形象）的解析状态；
   - 在 466×466 AMOLED 圆屏主页向左滑动或点击底部“设置中心”按钮，逐一测试本机圆屏设置菜单：屏幕亮度滑块（10..100%）、扬声器音量滑块（0..100%）、扬声器开关、麦克风增益滑块（0..36 dB）、夜间免打扰开关（屏蔽普通播报但不屏蔽高危审批弹窗）、自动熄屏休眠档位、形象外观切换（星椋鸟 466P 超清 / BotBod 像素风）、界面语言切换（简体中文 / English）以及第三页由中枢 `bot.list` 实时同步的个人智能体切换列表、设备网络状态与重启/重置二次确认按钮；
   - 通过串口依次发送 `>brightness=35`、`>sleep=180`、`>volume=60`、`>speaker=1`、`>mic_gain=20`、`>dnd=1`、`>dnd=0`、`>lang=en`、`>lang=zh`、`>avatar.motion.select=botbod-pixel`、`>avatar.motion.select=starling-fluff` 与 `>status`，核验网页调参台、本机设置菜单与硬件三向持久化同步。
2. **期望串口回执**：
   - 开机日志明确输出：`双外观引擎就绪: active=starling-fluff, BBHD01_466P=ready, BBPIX01=ready`；
   - 五大调参命令严格返回 `cmd <key>=<value> -> ok`（越界返回 `cmd <key>=<value> -> error`），再次发送 `>status` 返回的 `device` 嵌套字段与最新设定值一致且重启不丢失。
3. **圆屏现象**：
   - 466×466 圆屏主页以 30 FPS 丝滑呈现星椋鸟视网膜超清微表情与思源黑体中文字幕（无方框、无撕裂、不越出圆形安全区），三页横滑与本机滑块调参跟手流畅，空闲超时自动熄屏且触摸/按键瞬间唤醒。
4. **通过判定标准**：
   - `BBHD01` 466P 超清与 `BBPIX01` 双外观包热切换正常，本机设置中心与五大串口调参 100% 持久闭环。

---

### 第 4 项：多智能体查询与实体按键热切换验证

1. **操作步骤**：
   - 在已连接的 BotBod 中枢确认至少启用了两名个人智能体（例如 `grok-bot` 与 `coze`），设备连上 WSS 后会自动发起 `BBP-Lite/1.0` 扩展原语 `bot.list` 同步最新列表并动态重建第三页按钮，也可通过 `GET /device/bots` 核查在线列表；
   - 短按微雪 1.75C 下方 **BOOT** 键触发本地循环切 Bot（固件发送 `bot.switch` 请求），或由中枢控制台直接向该设备下发 `bot.switch` 切换结果。
2. **期望串口回执**：
   - 中枢侧立即收到设备发出的 `bot.switch`（`direction: "request"`，`target_bot_id` 为下一可用智能体）并回发 `bot.switch`（`direction: "result"`，`ok: true`，`active_bot_id` 更新）；
   - 设备端串口与网络任务保持非阻塞响应，无看门狗超时或断连。
3. **圆屏现象**：
   - 圆屏底部状态字幕即时刷新为新激活的智能体标识，超长文本自动省略裁剪，主屏刷新不冻结。
4. **通过判定标准**：
   - 实体键触发与中枢下发两种路径均在秒级完成 `bot.switch` 双向闭环，中枢路由状态与圆屏显示 100% 同步。

---

### 第 5 项：466×466 圆屏异步审批弹窗与双按键/超时故障闭锁

本项须完整验证 **短按 BOOT 允许**、**短按 PWR 拒绝与按键归还**、**触摸交互安全区隔离** 与 **TTL 超时故障闭锁** 四种分支，建议将测试审批 `ttl_seconds` 设为 `15` 秒依次触发独立审批请求：

1. **操作步骤与分支验证**：
   - 由中枢经 `BBP-Lite/1.0` 下发 `approval.request`（携带唯一 `approval_id`、`interaction_id`、一次性 `nonce_token`、标题、摘要与 `ttl_seconds`）：
     - **分支 A（短按 BOOT 允许）**：弹窗显现后短按机身下方 **BOOT** 键；
     - **分支 B（短按 PWR 拒绝与双边沿归还）**：再次触发新审批，短按机身上方 **PWR** 键拒绝；弹窗关闭 `1` 秒后，测试正常按压 **PWR** 键确认已平滑恢复对讲功能，无卡键或释放边沿误触录音；
     - **分支 C（安全区居中与连续入队）**：快速触发并观察审批面板（支持最多 4 项队列 `BOTBOD_APPROVAL_QUEUE_CAP`），确认无界面重叠或底层误触；
     - **分支 D（超期故障闭锁）**：触发新审批（例如 `ttl_seconds = 10`），不做任何按键操作，静待超时归零并在归零瞬间补按按键。
2. **期望串口与中枢回执**：
   - 每次审批仅通过 `BBP-Lite/1.0` 上报**唯一一次** `approval.decision`，且原样携带对应 `approval_id`、`interaction_id` 与 `nonce_token`：
     - 分支 A：`decision: "approve"`、`source: "physical_button"`；
     - 分支 B：`decision: "deny"`、`source: "physical_button"`，且后续按键释放边沿已被清洗；
     - 分支 D：`decision: "timeout"`、`source: "timeout_fail_closed"`，中枢安全层严格按故障闭锁拒绝，超时后的补按输入被本地忽略，重放旧 `nonce_token` 被中枢拦截。
3. **圆屏现象**：
   - 审批面板严格居中显示在 `315×315 px` 圆形安全区内，标题与摘要清晰可读，同时角色状态切入审批警示态；落锤裁决或超时闭锁后弹窗立即隐藏。
4. **通过判定标准**：
   - 4 种分支裁决结果与中枢收到的终态 100% 吻合；多击或并发入队不引发双发、崩溃或按键粘连；超时绝不误放行。

---

### 第 6 项：全链路点按持续监听语音问答、独立关麦与审计防篡改闭环

1. **操作步骤**：
   - 设备回到待机主屏后，**短按一次**机身上方 **PWR** 键开启持续监听，面向麦克风清晰口述一条常规问答或工具调用指令，**再短按一次 PWR 键**结束采集并提交（同时验证开启独立“关闭麦克风”开关后，PWR 对话、录音笔记与环境探测采音均被彻底阻断）；
   - 待中枢识别、路由并返回回复后，前往 BotBod 中枢控制台查看对话记录，并在中枢宿主机运行审计账本离线验真命令检查第 5 项审批与本次工具调用记录：
     ```bash
     .venv/bin/python -m botbod_hub.audit_cli verify \
       --ledger /var/lib/botbod/audit/ledger.jsonl \
       --db /var/lib/botbod/db/botbod.sqlite3
     ```
2. **期望串口与中枢回执**：
   - 主页首次短按 **PWR** 键即发出 `turn.start`（`modality: "voice"`、`codec: "pcm16le"`、`sample_rate: 16000`）与连续 16 字节大端帧头二进制音频帧；再次短按即发出 `turn.end`；
   - 收到中枢下行 `turn.delta` / `turn.done` 文本及 16 字节帧头 PCM16LE 播报音频帧并经扬声器清晰播放，WSS 长连接全程稳定不断连；
   - `audit_cli verify` 返回哈希链校验通过，完整追溯第 5 项审批的裁决来源、时间戳与脱敏摘要。
3. **圆屏现象**：
   - 首次短按 **PWR** 键进入倾听态，再次短按进入思索态，收到流式回复进入播报态并在底部刷新字幕，结束后平滑落回待机态；打开独立关麦后立即呈现关麦状态且不可启动录音。
4. **通过判定标准**：
   - 语音对话往返流畅清晰，独立关麦后采音/探测/上行计数零增长，中枢 SQLite WAL 与 JSONL 双态审计账本哈希链 100% 校验通过。

---

## 四、验收签收清单

| 验收项 | 关键验证点 | 结果（通过/不通过） | 备注与串口日志归档文件名 |
|---|---|---|---|
| 第 1 项 | 逐分区刷写、`0x10000` 偏移、`watchdog-reset`、`>version`（`0.3.2`）与 `>status` 匹配、NVS 零破坏、本地自检通过才确认 OTA | | |
| 第 2 项 | 四合一串口配网 5 项 `@... ok`、令牌 SHA-256 脱敏、免蓝牙 `/device_token/mint` 自激活并发送 `device.manifest` | | |
| 第 3 项 | `botbod_idle.bbpix`（`BBPIX01`）与 `starling_fluff_466_jpg.bbhd`（`BBHD01`）解析就绪、独立关麦与增益分离、五大调参闭环 | | |
| 第 4 项 | `GET /device/bots` / `bot.list` 与 BOOT 键 / 中枢 `bot.switch` 秒级热切、屏幕字幕同步刷新 | | |
| 第 5 项 | `315×315 px` 安全区居中弹窗、编号/版本/有效期绑定防错选、双键冲突默认拒绝、提交中等待中枢回执、`nonce_token` 唯一核销 | | |
| 第 6 项 | PWR 点按启停 `BBP-Lite/1.0` 语音问答、关麦硬阻断、扬声器播报、`audit_cli verify` 审计哈希链校验通过 | | |
