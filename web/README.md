# BotBod 网页烧录与配置台

基于零构建原生 ES 模块架构的 BotBod 固件网页烧录、自主中枢配网与串口调参前端应用，可直接通过桌面端 Chrome 或 Edge 的 Web Serial 能力完成设备初始化与日常维护。

## 核心机制

### 1. 逐分区真实偏移烧录与 NVS 保护
- `make_manifest.py` 从 ESP-IDF 构建目录按各分区真实十六进制偏移逐片导出固件镜像与 `manifest.json`，严禁合并为单镜像，从而彻底避免以 `0xFF` 擦除 NVS 分区中的配对与无线配置。
- `make_manifest.py` 内置 `parse_nvs_ranges(table)` 与 `validate_manifest_dict(...)`，前端由独立模块 `manifest-validator.js` 导出 `validateManifest(manifest)`：
  - 硬拦截单 `0x0` 合并全片镜像；
  - 硬拦截与受保护 NVS 分区 `[0x9000, 0xf000)` 存在偏移落入、区间交集或未限定安全尺寸跨越的前导分片；
  - 校验 `new_install_improv_wait_time === 0` 与正整数 `min_flash_bytes`；
  - `manifest-loader.js` 在加载板卡清单后自动执行校验，发现违规清单时明确报错并禁用安装入口，同时利用递增请求序号防止快速切换板卡引起旧请求覆盖新板卡。

### 2. Flash 容量拦截与串口限速
- `flasher-hooks.js` 拦截 `window.esploader`，在 `eraseFlash` 与 `writeFlash` 前通过 `readFlashId()` 校验实机容量是否满足 `min_flash_bytes`，容量不足时跳过擦除并抛出 `LocalizedError("flash.tooSmall")`，探测异常不缓存以便重试。
- `paced-serial.js` 针对 CH342 等无硬件流控芯片（如 `boards.json` 中 Watcher 的 `pacing: { chunk: 32, factor: 2 }`），记录串口打开波特率并在写流时分片限速、及时释放底层写锁。

### 3. 自主中枢配网与设备令牌注入
- `botbod-provisioning.js` 提供 `validateHubUrl(url)`、`isBotBodToken(token)` 与 `sendProvisioning(port, { hubUrl, token })`：
  - 中枢地址仅允许 `http:` 或 `https:` 协议，拒绝空串、空白/控制字符、引号与内嵌账号密码；
  - 设备令牌须符合 `^bbsdk_[A-Za-z0-9._~+/-]{4,57}$`（总长 10–63 字节，无空格或控制字符）；
  - 串口按序下发 `>botbod_hub=<hubUrl>`（若提供）与 `>botbod_token=<token>`，并分别等待 `@botbod_hub ok` 与 `@botbod_token ok` 确认，打开串口时保持 `DTR=false, RTS=false` 避免误触发复位。
- `token-memory.js` 默认不持久化凭据，仅在用户主动勾选记住并确认成功送达设备后，才写入 `botbod-web-flasher:sdk-token` 与 `botbod-web-flasher:hub-url`。

### 4. 版本一致性校验与五项串口调参
- `version-read.js` 在烧录前与烧录后分别通过 `>version` 读取 `@version` 与启动横幅，由 `flasher-core.js` 的 `versionsMatch` 校验一致后方才提示完成，并区分写前取消、写前失败、擦除未写、部分写入中止四类状态提示。
- `device-settings.js` 通过 `>status` 与白名单串口命令读写五项受控硬件参数：`brightness`（10..100）、`sleep`（0..3600）、`volume`（0..100）、`speaker`（严格布尔型）、`mic_gain`（0..36），写前使用 `Object.hasOwn` 拦截全部禁止键与越界值，写后等待 `cmd <key>=<wire> -> ok` 并再次 `>status` 回读验证一致性。

### 5. 日志脱敏、防跨站脚本与三语支持
- `flasher-core.js` 的 `redactText(text)` 保持 `<redacted: <len> chars, sha256 <8hex>>` 指纹格式，脱敏 `bbsdk_`、`bbrt_`、`bbdt_`、`bbvm_` 令牌、`Bearer` 授权头、`>botbod_token=` / `>device_token=` / `>token=` / `>wifi.pass=` 串口命令及敏感 JSON 字段；下载日志文件命名为 `botbod-web-flasher-<board>-<YYYYMMDD-HHMMSS>.txt`。
- 全站所有文件严禁使用 `innerHTML`、`insertAdjacentHTML`、`outerHTML`、`document.write`、`eval(`、`new Function(`，所有动态内容全部经由 `.textContent`、`document.createTextNode()` 与白名单 `renderRich()` 纯文本渲染。
- `i18n-core.js` 统一为刷机台（`i18n.js`）、控制台（`console-i18n.js`）与角色画廊（`avatars-i18n.js`）提供 `zh-CN` / `en` / `ja` 三语归一化、URL `?lang=` 覆盖与跨页面共享存储键 `botbod.ui.lang`（自动平滑迁移历史旧键），并通过 `X-BotBod-Lang` 请求头与后端保持语言同步。

## 本地运行与离线测试

在本地静态启动网页服务：

```sh
python3 -m http.server 8000 --bind 127.0.0.1 --directory web
```

运行 Node 22 离线单元测试、Python 清单测试与全仓合规门控：

```sh
node --test web/tests/*.test.mjs
.venv/bin/python -m unittest discover -s web -p "test_*.py"
.venv/bin/python scripts/check_compliance.py --root . --format json
```
