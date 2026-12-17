// BotBod 网页烧录与配置台三语国际化模块（支持简体中文、英文、日文）
//
// index.html 通过 data-i18n="key"（文本内容）与 data-i18n-label="key"（无障碍标签）绑定词条；
// 脚本内部通过 t(key, params) 或 LocalizedError 延迟渲染。
// 所有文本一律作为纯文本写入 DOM，严禁当作 HTML 解析执行。

import {
  DEFAULT_LEGACY_LANG_KEYS,
  SUPPORTED_LANGS,
  UI_LANG_STORAGE_KEY,
  applyDocumentTranslations,
  createTranslator,
  detectInitialLang,
  persistLang,
  syncLangToUrl,
  tryNormalizeLang,
} from "./i18n-core.js";

export const STRINGS = Object.freeze({
  "zh-CN": Object.freeze({
    "page.title": "BotBod 网页烧录与配置台",
    "page.lede": "直接通过桌面端 Chrome 或 Edge 浏览器，将开源 BotBod 固件烧录至您的 ESP32 开发板。",
    "page.noscript": "本网页烧录台需要启用 JavaScript，请开启后使用桌面端 Chrome 或 Edge 浏览器访问。",
    "nav.backConsole": "返回 BotBod 控制台",
    "nav.avatarGallery": "60 FPS 角色画廊",

    "lang.label": "界面语言",

    "token.heading": "中枢配置与设备令牌",
    "token.change": "修改",
    "token.clear": "清除",
    "token.intro.before": "设备需配置自托管中枢地址与 ",
    "token.intro.after": " 自主设备令牌以完成安全配网（例如在 BotBod 中枢控制台生成）。配置将在烧录完成后经由 USB 串口写入设备非易失存储区。",
    "hub.label": "BotBod 中枢服务地址（可选）",
    "hub.placeholder": "https://hub.botbod.invalid",
    "hub.invalid": "中枢地址格式无效：仅支持 http:// 或 https:// 协议，且不得包含空白、控制字符或内嵌账号密码。",
    "hub.note": "填写自托管中枢根地址（如 https://hub.botbod.invalid 或 http://127.0.0.1:8000）；留空则仅下发设备令牌。",
    "hub.sending": "正在向设备写入中枢服务地址…",
    "hub.rejected": "设备拒绝了该中枢地址，请检查地址格式与长度。",
    "hub.storeFailed": "设备未能保存中枢地址（{answer}）。",
    "hub.noAnswer": "设备未响应中枢地址配置指令，请确认已烧录兼容固件并选择了正确的控制台串口。",
    "token.label": "BotBod 设备令牌",
    "token.invalid": "设备令牌格式无效：须以 bbsdk_ 开头且总长 10–63 个安全字符，不能包含空格或换行。",
    "wifi.invalidSsid": "Wi-Fi 名称无效：长度须为 1–32 字节 UTF-8，且不能包含换行或控制字符。",
    "wifi.invalidPassword": "Wi-Fi 密码无效：开放热点请留空，加密网络须为 8–63 字节 UTF-8 且不能包含换行或控制字符。",
    "wifi.ssidFailed": "设备拒绝了 Wi-Fi 名称配置（{answer}）。",
    "wifi.passFailed": "设备拒绝了 Wi-Fi 密码配置（{answer}）。",
    "wifi.connectFailed": "设备拒绝执行 Wi-Fi 连接指令（{answer}）。",
    "token.remember": "在此浏览器中记住配置与令牌",
    "token.forgetSaved": "忘记已保存凭据",
    "token.rememberNote": "默认关闭。勾选后，仅当凭据成功送达设备时才会明文保存在当前浏览器的本地存储中；任何可访问该浏览器配置文件的用户均可读取。取消勾选或点击“忘记已保存凭据”即可立即删除。",

    "install.heading": "固件烧录",
    "install.board": "目标开发板",
    "install.allPorts": "显示全部串口设备（不按当前开发板 USB 标识过滤）",
    "install.noToken": "尚未填写设备令牌。您仍可先烧录固件，但设备需在写入令牌后才能连接中枢配网。",
    "install.button": "连接并烧录",
    "install.unsupported": "当前浏览器不支持 Web Serial，请使用桌面端 Chrome 或 Edge 浏览器。",
    "install.notAllowed": "Web Serial 需要在安全连接（https 或 localhost）下使用。",
    "install.note": "烧录期间请保持本标签页处于前台。按分区偏移增量升级会保留 NVS 中的设备配对、Wi-Fi 设置与现有令牌。写入完成后，页面将自动回读设备运行版本并下发配置与令牌。",
    "install.dialogLanguage": "提示：底层烧录进度弹窗组件以英文显示。",
    "install.holdsPort": "下方的“设备参数设置”正在占用串口，请先断开连接后再执行烧录。",
    "install.written": "固件写入完成，正在回读设备运行版本…",
    "install.checking": "正在回读并校验设备运行版本…",
    "install.noVersion": "固件已写入，但未能读取到设备版本号，无法确认升级结果。请重新插拔设备 USB 后，在“已安装固件？”中使用“检查版本”。",
    "install.wrongVersion": "版本校验未通过：设备当前报告版本为 {version}，而非预期的 {expected}。请重新烧录。",
    "install.wrongVersionUnknown": "版本校验未通过：设备报告版本为 {version}，与当前页面清单不匹配。请重新烧录。",
    "install.needToken": "固件已安装并校验通过（当前版本 {version}）。请在步骤 1 填写设备令牌，随后在“已安装固件？”中下发至设备。",
    "install.sendingToken": "版本校验通过（{version}），正在向设备下发配置与令牌…",
    "install.tokenFailed": "固件 {version} 已成功安装并通过校验，但配置下发失败：{error}",
    "install.done": "全部完成！设备已运行 {version} 并按 BotBod 配置重启生效。",

    "manifest.invalid": "烧录清单校验失败：{reason}",
    "manifest.missing": "当前开发板（{board}）暂未提供可刷写固件清单，已禁止写入。",
    "manifest.nvsProtected": "已阻止烧录：清单包含单 0x0 合并全片镜像或与 NVS 保留分区 [0x9000, 0xf000) 重叠，继续烧录将擦除设备配对与 Wi-Fi 配置。",

    "stop.cancelled": "未写入任何内容，设备仍运行原版本 {version}。",
    "stop.cancelledUnknown": "未写入任何内容，设备仍运行原有固件。",
    "stop.failed": "烧录在开始写入前中止，未修改任何内容，设备仍运行 {version}。",
    "stop.failedUnknown": "烧录在开始写入前中止，未修改任何内容，设备仍运行原有固件。",
    "stop.erased": "烧录在擦除 Flash 后、写入新固件前中止：设备当前无法启动，请保持连接并重新烧录。",
    "stop.partial": "烧录在写入中途被中断：新固件仅部分写入，设备可能无法正常启动，请勿断开并立即重新烧录。",

    "transfer.noTouch": "在界面提示“全部完成”之前，请勿拔出 USB 线或触碰设备。",
    "transfer.wrist": "请先将穿戴设备从手腕取下并静置在桌面：晃动唤醒可能中断烧录传输。",

    "log.save": "保存日志",
    "log.note": "遇到问题时可下载本次会话日志用于排查。日志已对所有令牌与密钥执行长度和 SHA-256 指纹脱敏。",

    "token.sending": "正在通过串口向设备下发配置与令牌…",
    "token.sent": "已成功下发！设备将保存 BotBod 凭据并重启生效。",
    "token.openFailed": "无法打开串口（{error}），请先关闭烧录弹窗或其他串口监视器。",
    "token.rejected": "设备拒绝了该令牌，请确认令牌格式符合固件要求。",
    "token.storeFailed": "设备保存令牌失败（{answer}）。",
    "token.writeTimeout": "串口写入阻塞超时。请拔下设备 USB 以释放端口，重新插入后再试。",
    "version.writeTimeout": "串口写入阻塞超时。请拔下设备 USB 以释放端口，重新插入后再试。",
    "token.noAnswer": "设备未响应配置指令。请确认已烧录兼容固件并选择了正确的控制台串口；如仍无响应请重插 USB 后再试。",

    "already.summary": "已安装固件？直接下发配置或检查版本",
    "already.note": "适用于已运行兼容固件的设备，点击后请选择对应的控制台串口。",
    "already.send": "下发配置与令牌",
    "already.checkVersion": "检查版本",
    "already.holds": "请先断开下方“设备参数设置”的串口连接。",
    "already.needToken": "请先在步骤 1 输入有效的 BotBod 设备令牌。",

    "version.asking": "正在向设备查询当前固件版本…",
    "version.none": "未能读取到设备版本号，请确认已烧录兼容固件并选择了正确的控制台串口。",
    "version.current": "设备当前运行 {version}，与本页为 {board} 提供的目标版本一致。",
    "version.other": "设备当前运行 {version}，本页为 {board} 提供的目标版本为 {expected}。",
    "version.noBuild": "设备当前运行 {version}，本页暂未配置 {board} 的固件清单。",

    "settings.summary": "设备参数设置",
    "settings.intro": "通过 USB 控制台读取并修改屏幕亮度、自动熄屏与音频参数。仅作用于这五项允许参数，不会改动 Wi-Fi 或配对凭据。",
    "settings.connect": "连接设备",
    "settings.disconnect": "断开连接",
    "settings.reload": "重新读取",

    "setting.brightness": "屏幕亮度",
    "setting.sleep": "自动熄屏时间",
    "setting.sleepUnit": "秒（设为 0 表示常亮）",
    "setting.volume": "扬声器音量",
    "setting.speaker": "扬声器开关",
    "setting.speakerOn": "开启",
    "setting.mic_gain": "麦克风增益",

    "settings.save": "保存修改",
    "settings.unsaved": "{count} 项未保存",
    "settings.device": "{board} · {name} · 固件 {fw} · Wi-Fi {wifi}",
    "settings.unknown": "未知",
    "settings.all": "设备上报的完整状态字段",
    "settings.reading": "正在读取设备状态…",
    "settings.current": "已同步设备当前参数。",
    "settings.saving": "正在写入并回读校验…",
    "settings.saved": "已保存！设备已确认全部修改且回读一致。",
    "settings.disconnected": "已断开串口连接。",
    "settings.unplugged": "设备已拔出断开。",
    "settings.talkFailed": "与设备串口通信失败，请检查数据线后重试。",
    "settings.saveFailed": "{setting}保存失败：{error}",
    "settings.notSaved": "{setting}：未能成功保存。",

    "error.KEY": "禁止修改该参数键名。",
    "error.VALUE": "参数值超出允许范围或类型不合法。",
    "error.STATUS": "设备返回的状态数据格式异常，请重新读取。",
    "error.OPEN": "无法打开串口（{error}），请关闭占用串口的其他程序后重试。",
    "error.CONNECT_TIMEOUT": "连接设备控制台超时。请确认设备运行兼容固件且选择了控制台串口，或重插 USB 后重试。",
    "error.DISCONNECTED": "设备已断开连接，请重新连接。",
    "error.NOT_CONNECTED": "请先连接设备。",
    "error.TIMEOUT": "等待设备响应超时，请点击“重新读取”确认状态。",
    "error.REJECTED": "设备拒绝接受该参数值。",
    "error.READBACK": "设备回读值与写入值不一致，请重新读取检查。",
    "error.CLOSED": "连接已关闭。",
    "error.CLOSE": "无法关闭串口（{error}），请拔下设备 USB 后重新插入。",

    "status.board": "开发板",
    "status.chat": "USB 串口对话支持",
    "status.device.name": "设备名称",
    "status.device.fw": "固件版本",
    "status.device.battery": "电池电量（%）",
    "status.device.wifi.on": "Wi-Fi 开关",
    "status.device.wifi.state": "Wi-Fi 状态",
    "status.device.wifi.ssid": "Wi-Fi 网络",
    "status.device.wifi.ip": "IP 地址",
    "status.device.wifi.rssi": "Wi-Fi 信号强度（dBm）",
    "status.device.hub.host": "中枢主机",
    "status.device.hub.vm": "中枢节点",
    "status.device.hub.token": "已配置中枢凭据",
    "status.device.hub.state": "中枢连接状态",
    "status.device.link.paired": "已配对",
    "status.device.link.state": "链路状态",
    "status.device.volume": "扬声器音量（%）",
    "status.device.speaker": "扬声器开启",
    "status.device.mic_gain": "麦克风增益（dB）",
    "status.device.brightness": "屏幕亮度（%）",
    "status.device.sleep": "自动熄屏时间（秒）",
    "status.device.last": "最近执行指令",

    "flash.tooSmall": "当前固件需要 {needed} MB Flash，但所连接开发板仅有 {size} MB。请核对所选开发板型号；设备未作任何写入。",
    "flash.unknownSize": "无法确认所连接开发板的 Flash 容量（当前固件要求至少 {needed} MB），已禁止写入以防损坏设备。",
    "flash.chipMismatch": "所连接芯片型号（{detected}）与目标固件要求（{expected}）不匹配，已禁止写入。",

    "footer.boot.before": "未识别到开发板串口？部分开发板需按住 ",
    "footer.boot.after": " 键再插入 USB。",
    "footer.built.before": " 构建版本：",
    "footer.built.after": "",

    "note.botbod-waveshare-s3-175c": "烧录前请确认手头开发板为 **1.75C（32 MB Flash）** 型号。不带 C 后缀的 1.75 型号引脚接线不同，但 USB 接口外观相同。",
    "note.botbod-sensecap-watcher": "请选择编号较大的**第二个** USB Dual_Serial 串口（第一个端口对应摄像头芯片）。本开发板写入速度较慢约需 4 分钟，请保持标签页位于前台。由于每台设备的出厂 NVS 数据唯一，**务必提前备份**且切勿执行整片擦除：`python -m esptool --chip esp32s3 -p PORT read-flash 0x9000 0x32000 nvsfactory.bin`",
    "note.botbod-aipi": "BotBod 固件将替换 AIPI 出厂固件。如需日后恢复，请先备份整片 Flash：`python -m esptool --chip esp32s3 -p PORT read-flash 0 ALL aipi-factory.bin`",
    "note.botbod-m5stack-sticks3": "StickS3 出厂运行 UiFlow2 并关闭了 USB 串口。首次烧录前需先按硬件说明开启下载模式并备份整片 Flash，随后立即从本页烧录；更新迭代时无需重复此操作。",
    "note.home-assistant-voice": "BotBod 固件将替换 ESP32-S3 上的 ESPHome（XMOS 音频芯片固件保持不变）。如需日后恢复，请先备份：`python -m esptool --chip esp32s3 -p PORT read-flash 0 ALL voice-pe-factory.bin`",
    "note.botbod-m5stack-stopwatch": "BotBod 固件将替换 M5Stack 出厂固件。如需日后恢复，请先备份：`python -m esptool --chip esp32s3 -p PORT read-flash 0 ALL stopwatch-factory.bin`",
    "note.botbod-m5stack-stickc-plus2": "BotBod 固件将替换 M5Stack 出厂固件。如需日后恢复，请先备份：`python -m esptool --chip esp32 -p PORT -b 230400 read-flash 0 0x800000 plus2.bin`",
    "note.botbod-m5stack-core2": "仅适用于 **Core2 v1.0**（v1.1 电源管理芯片不同暂不兼容，可查看背面贴纸确认）。烧录前请先备份出厂固件：`python -m esptool --chip esp32 -p PORT -b 230400 read-flash 0 0x1000000 core2.bin`",
    "note.botbod-waveshare-s3-175": "烧录前请确认开发板为**不带 C 后缀的 1.75** 型号。1.75C 接线不同但 USB 接口外观相同。",
    "note.botbod-waveshare-s3-216": "BotBod 固件将替换 Waveshare 出厂演示程序。如需日后恢复，请先备份：`python -m esptool --chip esp32s3 -p PORT -b 921600 read-flash 0 0x1000000 waveshare-2.16-factory.bin`",
    "note.reterminal-sticky": "烧录约需 3 分钟，请保持标签页位于前台。如需日后恢复 Seeed 出厂固件，请先备份：`python -m esptool --chip esp32s3 -p PORT read-flash 0 ALL sticky-factory.bin`",
  }),

  en: Object.freeze({
    "page.title": "BotBod Web Flasher",
    "page.lede": "Flash open-source BotBod firmware onto your ESP32 board straight from Chrome or Edge on a desktop computer.",
    "page.noscript": "This web flasher needs JavaScript. Turn it on and use Chrome or Edge on a desktop computer.",
    "nav.backConsole": "Back to BotBod Console",
    "nav.avatarGallery": "60 FPS Avatar Gallery",

    "lang.label": "Language",

    "token.heading": "Hub Configuration & Device Token",
    "token.change": "Change",
    "token.clear": "Clear",
    "token.intro.before": "Your device needs a self-hosted hub URL and a ",
    "token.intro.after": " device token to pair (generated in your BotBod hub console). They are sent over USB serial after flashing and retained across partition-safe updates.",
    "hub.label": "BotBod hub URL (optional)",
    "hub.placeholder": "https://hub.botbod.invalid",
    "hub.invalid": "Invalid hub URL: only http:// or https:// URLs without spaces, control characters, or embedded credentials are allowed.",
    "hub.note": "Enter your self-hosted hub origin (for example https://hub.botbod.invalid or http://127.0.0.1:8000), or leave blank to send the device token only.",
    "hub.sending": "Sending hub URL to the device…",
    "hub.rejected": "The device rejected that hub URL. Check its format and length.",
    "hub.storeFailed": "The device couldn't store the hub URL ({answer}).",
    "hub.noAnswer": "The device didn't answer the hub configuration command. Check it runs compatible firmware and you picked its console port.",
    "token.label": "BotBod device token",
    "token.invalid": "Invalid device token: it must start with bbsdk_, be 10–63 safe characters long, and contain no spaces or line breaks.",
    "wifi.invalidSsid": "Invalid Wi-Fi SSID: must be 1–32 UTF-8 bytes without line breaks or control characters.",
    "wifi.invalidPassword": "Invalid Wi-Fi password: leave blank for open networks, or use 8–63 UTF-8 bytes without line breaks or control characters.",
    "wifi.ssidFailed": "The device rejected the Wi-Fi SSID ({answer}).",
    "wifi.passFailed": "The device rejected the Wi-Fi password ({answer}).",
    "wifi.connectFailed": "The device rejected the Wi-Fi connect command ({answer}).",
    "token.remember": "Remember hub URL and token in this browser",
    "token.forgetSaved": "Forget saved credentials",
    "token.rememberNote": "Off unless you tick it. When enabled, credentials are saved unencrypted in this browser's local storage once delivered to a device, so anyone using this browser profile can read them. Untick or press Forget saved credentials to delete them.",

    "install.heading": "Install",
    "install.board": "Board",
    "install.allPorts": "Show all serial ports, not just this board's USB device",
    "install.noToken": "You haven't entered a device token yet. You can still flash firmware now, then send a token before pairing.",
    "install.button": "Connect & install",
    "install.unsupported": "Your browser doesn't support Web Serial. Use Chrome or Edge on a desktop computer.",
    "install.notAllowed": "Web Serial needs a secure (https or localhost) connection.",
    "install.note": "Keep this tab in front while installing. Partition-offset updates keep pairing, Wi-Fi settings, and credentials in NVS. After flashing finishes, the page verifies the running version and provisions your hub settings.",
    "install.dialogLanguage": "",
    "install.holdsPort": "Device settings below is connected to a device. Disconnect it there before installing.",
    "install.written": "Written. Checking the version on the device…",
    "install.checking": "Checking the version on the device…",
    "install.noVersion": "The firmware is written, but the device didn't report its version, so this can't confirm the update. Unplug the device, plug it back in, then use Check version under \"Already installed?\".",
    "install.wrongVersion": "The update didn't take: the device reports {version}, not {expected}. Install again.",
    "install.wrongVersionUnknown": "The update didn't take: the device reports {version}, not this page's version. Install again.",
    "install.needToken": "Installed and checked: the device runs {version}. Enter your device token in step 1, then send it under \"Already installed?\".",
    "install.sendingToken": "The device runs {version}. Sending configuration and token…",
    "install.tokenFailed": "{version} is installed and checked, but provisioning failed: {error}",
    "install.done": "Done. The device runs {version} and restarts with your BotBod configuration.",

    "manifest.invalid": "Manifest validation failed: {reason}",
    "manifest.missing": "No flashable firmware manifest is available for {board}; flashing is disabled.",
    "manifest.nvsProtected": "Flashing blocked: manifest uses a single 0x0 merged image or overlaps the protected NVS range [0x9000, 0xf000), which would wipe pairing and Wi-Fi settings.",

    "stop.cancelled": "Nothing was installed; your device still runs {version}.",
    "stop.cancelledUnknown": "Nothing was installed; your device still runs the firmware it had.",
    "stop.failed": "The update stopped before it finished. Nothing was installed; your device still runs {version}.",
    "stop.failedUnknown": "The update stopped before it finished. Nothing was installed; your device still runs the firmware it had.",
    "stop.erased": "The update stopped before it finished: the device was erased and nothing new was installed, so it won't start until you install again.",
    "stop.partial": "The update stopped before it finished: the new firmware is only partly written, so the device may not start. Keep it plugged in and install again.",

    "transfer.noTouch": "Don't unplug or touch the device until this says Done.",
    "transfer.wrist": "Take the wearable device off your wrist and set it down first: moving it can wake it and stall the update.",

    "log.save": "Save log",
    "log.note": "Something went wrong? Save this page's log for troubleshooting. Every token and secret is masked with its length and SHA-256 fingerprint.",

    "token.sending": "Sending configuration and token to the device…",
    "token.sent": "Done. The device restarts with your BotBod credentials.",
    "token.openFailed": "Couldn't open the port ({error}). Close the installer dialog or other serial monitors first.",
    "token.rejected": "The device rejected that device token.",
    "token.storeFailed": "The device couldn't store the token ({answer}).",
    "token.writeTimeout": "The serial write stalled. Unplug the device to release the port, then plug it back in and retry.",
    "version.writeTimeout": "The serial write stalled. Unplug the device to release the port, then plug it back in and retry.",
    "token.noAnswer": "The device didn't answer. Check it runs compatible firmware and you picked its console port. If it still doesn't answer, unplug it, plug it back in and try again.",

    "already.summary": "Already installed? Send configuration or check version",
    "already.note": "For a device running compatible firmware. Pick its console port when asked.",
    "already.send": "Send configuration to device",
    "already.checkVersion": "Check version",
    "already.holds": "Disconnect Device settings below first.",
    "already.needToken": "Enter a valid BotBod device token in step 1 first.",

    "version.asking": "Asking the device for its version…",
    "version.none": "The device didn't report its version. Check it runs compatible firmware and you picked its console port.",
    "version.current": "This device runs {version}, the version this page installs for {board}.",
    "version.other": "This device runs {version}. This page installs {expected} for {board}.",
    "version.noBuild": "This device runs {version}. This page has no build for {board}.",

    "settings.summary": "Device settings",
    "settings.intro": "Read and update display and audio settings over USB serial. Only these five allowed parameters are modified; Wi-Fi and pairing credentials remain untouched.",
    "settings.connect": "Connect to device",
    "settings.disconnect": "Disconnect",
    "settings.reload": "Reload",

    "setting.brightness": "Brightness",
    "setting.sleep": "Screen sleep",
    "setting.sleepUnit": "seconds; 0 keeps it on",
    "setting.volume": "Speaker volume",
    "setting.speaker": "Speaker",
    "setting.speakerOn": "On",
    "setting.mic_gain": "Microphone gain",

    "settings.save": "Save changes",
    "settings.unsaved": "{count} unsaved",
    "settings.device": "{board} · {name} · firmware {fw} · Wi-Fi {wifi}",
    "settings.unknown": "unknown",
    "settings.all": "Everything the device reports",
    "settings.reading": "Reading the device's settings…",
    "settings.current": "These are the device's current settings.",
    "settings.saving": "Saving…",
    "settings.saved": "Saved. The device confirmed every change.",
    "settings.disconnected": "Disconnected.",
    "settings.unplugged": "The device was unplugged.",
    "settings.talkFailed": "Couldn't talk to the device. Check the cable and try again.",
    "settings.saveFailed": "{setting}: {error}",
    "settings.notSaved": "{setting}: couldn't save it.",

    "error.KEY": "This page can't change that setting.",
    "error.VALUE": "That value is out of range.",
    "error.STATUS": "The device's status didn't make sense. Reload to try again.",
    "error.OPEN": "Couldn't open the port ({error}). Close other serial monitors and try again.",
    "error.CONNECT_TIMEOUT": "The device didn't answer. Check it runs compatible firmware and you picked its console port, or unplug it, plug it back in and try again.",
    "error.DISCONNECTED": "The device was unplugged. Connect it again.",
    "error.NOT_CONNECTED": "Connect the device first.",
    "error.TIMEOUT": "The device didn't answer. Reload to see its settings.",
    "error.REJECTED": "The device didn't accept that value.",
    "error.READBACK": "The device reports a different value. Reload to see its settings.",
    "error.CLOSED": "Disconnected.",
    "error.CLOSE": "Couldn't close the port ({error}). Unplug the device and plug it back in.",

    "status.board": "Board",
    "status.chat": "Chat over USB",
    "status.device.name": "Name",
    "status.device.fw": "Firmware",
    "status.device.battery": "Battery (%)",
    "status.device.wifi.on": "Wi-Fi on",
    "status.device.wifi.state": "Wi-Fi",
    "status.device.wifi.ssid": "Wi-Fi network",
    "status.device.wifi.ip": "IP address",
    "status.device.wifi.rssi": "Wi-Fi signal (dBm)",
    "status.device.hub.host": "Hub host",
    "status.device.hub.vm": "Hub VM",
    "status.device.hub.token": "Has hub credential",
    "status.device.hub.state": "Hub connection",
    "status.device.link.paired": "Paired",
    "status.device.link.state": "Link",
    "status.device.volume": "Speaker volume (%)",
    "status.device.speaker": "Speaker on",
    "status.device.mic_gain": "Microphone gain (dB)",
    "status.device.brightness": "Brightness (%)",
    "status.device.sleep": "Screen sleep (seconds)",
    "status.device.last": "Last command",

    "flash.tooSmall": "This build needs {needed} MB of flash, but this board has {size} MB. Check you picked the right board; nothing was changed on it.",
    "flash.unknownSize": "Unable to verify this board's flash capacity (this build requires at least {needed} MB). Flashing is blocked to prevent damaging the device.",
    "flash.chipMismatch": "Connected chip ({detected}) does not match the target build ({expected}); flashing is blocked.",

    "footer.boot.before": "Board not showing up? Some boards need you to hold ",
    "footer.boot.after": " while plugging in USB.",
    "footer.built.before": " Built from ",
    "footer.built.after": ".",

    "note.botbod-waveshare-s3-175c": "Check that your board is the **1.75C (32 MB flash)** before installing. The 1.75 without the C has different wiring, and its USB port looks the same.",
    "note.botbod-sensecap-watcher": "Pick the **second** USB Dual_Serial port, the one with the higher number; the first is the camera chip. Flashing is slow on this board, about 4 minutes; keep the tab in front. Factory NVS data is unique to each device, so **back it up first** and don't erase the device: `python -m esptool --chip esp32s3 -p PORT read-flash 0x9000 0x32000 nvsfactory.bin`",
    "note.botbod-aipi": "BotBod replaces the AIPI's factory firmware. To go back to it later, back up the flash first: `python -m esptool --chip esp32s3 -p PORT read-flash 0 ALL aipi-factory.bin`",
    "note.botbod-m5stack-sticks3": "Out of the box the StickS3 runs UiFlow2, which turns off its USB serial port. For the first install, enable download mode and back up the flash first, then install straight away; subsequent updates need none of this.",
    "note.home-assistant-voice": "BotBod replaces ESPHome on the ESP32-S3; the XMOS audio chip keeps its own firmware. To go back to ESPHome later, back up the flash first: `python -m esptool --chip esp32s3 -p PORT read-flash 0 ALL voice-pe-factory.bin`",
    "note.botbod-m5stack-stopwatch": "BotBod replaces M5Stack's factory firmware. To go back to it later, back up the flash first: `python -m esptool --chip esp32s3 -p PORT read-flash 0 ALL stopwatch-factory.bin`",
    "note.botbod-m5stack-stickc-plus2": "BotBod replaces M5Stack's factory firmware. To go back to it later, back up the flash first: `python -m esptool --chip esp32 -p PORT -b 230400 read-flash 0 0x800000 plus2.bin`",
    "note.botbod-m5stack-core2": "For the **Core2 v1.0** only; the v1.1 has a different power chip and isn't supported. The sticker on the back says which you have. Back up the factory firmware first: `python -m esptool --chip esp32 -p PORT -b 230400 read-flash 0 0x1000000 core2.bin`",
    "note.botbod-waveshare-s3-175": "Check that your board is the **1.75 without the C** before installing. The 1.75C has different wiring, and its USB port looks the same.",
    "note.botbod-waveshare-s3-216": "BotBod replaces Waveshare's factory demo. To go back to it later, back up the flash first: `python -m esptool --chip esp32s3 -p PORT -b 921600 read-flash 0 0x1000000 waveshare-2.16-factory.bin`",
    "note.reterminal-sticky": "Flashing takes about 3 minutes; keep the tab in front. To go back to Seeed's factory firmware later, back up the flash first: `python -m esptool --chip esp32s3 -p PORT read-flash 0 ALL sticky-factory.bin`",
  }),

  ja: Object.freeze({
    "page.title": "BotBod Webフラッシャー",
    "page.lede": "オープンソースのBotBodファームウェアを、PCのChromeまたはEdgeから直接ESP32ボードに書き込みます。",
    "page.noscript": "このWebフラッシャーにはJavaScriptが必要です。JavaScriptを有効にし、PCのChromeまたはEdgeをご利用ください。",
    "nav.backConsole": "BotBod コンソールへ戻る",
    "nav.avatarGallery": "60 FPS アバターギャラリー",

    "lang.label": "表示言語",

    "token.heading": "ハブ設定とデバイストークン",
    "token.change": "変更",
    "token.clear": "クリア",
    "token.intro.before": "実機のペアリングにはセルフホストのハブURLと ",
    "token.intro.after": " デバイストークンが必要です（BotBodハブ管理画面で発行）。インストール後にUSBシリアル経由で送信され、分割書き込み更新でも保持されます。",
    "hub.label": "BotBod ハブ URL（任意）",
    "hub.placeholder": "https://hub.botbod.invalid",
    "hub.invalid": "ハブURLが無効です。空白・制御文字・埋め込み認証情報を含まない http:// または https:// のみ使用できます。",
    "hub.note": "セルフホストのハブ基底URL（例: https://hub.botbod.invalid または http://127.0.0.1:8000）を入力してください。空欄の場合はトークンのみ送信します。",
    "hub.sending": "ハブURLを実機へ送信しています…",
    "hub.rejected": "実機がハブURLを拒否しました。形式と長さを確認してください。",
    "hub.storeFailed": "実機にハブURLを保存できませんでした（{answer}）。",
    "hub.noAnswer": "ハブ設定コマンドへの応答がありません。対応ファームウェアとコンソールポートを確認してください。",
    "token.label": "BotBod デバイストークン",
    "token.invalid": "有効なデバイストークンではありません。bbsdk_ で始まり、空白や改行を含まない10〜63文字の安全な文字列を指定してください。",
    "wifi.invalidSsid": "Wi-Fi 名が無効です。改行や制御文字を含まない 1〜32 バイトの UTF-8 文字列を指定してください。",
    "wifi.invalidPassword": "Wi-Fi パスワードが無効です。オープンネットワークは空欄、暗号化ネットワークは改行や制御文字を含まない 8〜63 バイトの UTF-8 文字列を指定してください。",
    "wifi.ssidFailed": "実機が Wi-Fi SSID の設定を拒否しました（{answer}）。",
    "wifi.passFailed": "実機が Wi-Fi パスワードの設定を拒否しました（{answer}）。",
    "wifi.connectFailed": "実機が Wi-Fi 接続コマンドを拒否しました（{answer}）。",
    "token.remember": "このブラウザーにハブURLとトークンを保存する",
    "token.forgetSaved": "保存した認証情報を削除",
    "token.rememberNote": "チェックを入れない限りオフです。オンにすると、実機に届いた時点でこのブラウザーのローカルストレージに暗号化せず保存されます。このプロファイルを使う全員が読み取れるため、削除する場合はチェックを外すか「保存した認証情報を削除」を押してください。",

    "install.heading": "インストール",
    "install.board": "ボード",
    "install.allPorts": "このボードのUSBデバイスだけでなく、すべてのシリアルポートを表示する",
    "install.noToken": "デバイストークンが未入力です。トークンなしでも書き込みは可能ですが、ペアリング前にトークン設定が必要です。",
    "install.button": "接続してインストール",
    "install.unsupported": "お使いのブラウザーはWeb Serialに対応していません。PCのChromeまたはEdgeをご利用ください。",
    "install.notAllowed": "Web Serialには安全な接続（httpsまたはlocalhost）が必要です。",
    "install.note": "書き込み中はこのタブを前面に保ってください。パーティション別オフセット更新により、NVS内のペアリング・Wi-Fi設定・認証情報は保持されます。書き込み完了後、バージョン照合とハブ設定を行います。",
    "install.dialogLanguage": "インストーラーのウィンドウは英語で表示されます。",
    "install.holdsPort": "下の「デバイス設定」が実機に接続されています。インストールするには先に切断してください。",
    "install.written": "書き込みが終わりました。実機のバージョンを確認しています…",
    "install.checking": "実機のバージョンを確認しています…",
    "install.noVersion": "ファームウェアは書き込まれましたが、実機からバージョンの応答がありませんでした。USBを抜き差ししてから「インストール済みの場合」の「バージョンを確認」をお使いください。",
    "install.wrongVersion": "更新が反映されていません。実機のバージョンは {version} で、{expected} ではありません。もう一度インストールしてください。",
    "install.wrongVersionUnknown": "更新が反映されていません。実機のバージョン {version} はこのページのバージョンと一致しません。もう一度インストールしてください。",
    "install.needToken": "インストールと確認が完了しました（{version}）。ステップ1でデバイストークンを入力し、「インストール済みの場合」から送信してください。",
    "install.sendingToken": "実機は {version} で動作しています。設定とトークンを送信しています…",
    "install.tokenFailed": "{version} のインストールと確認は完了しましたが、設定送信に失敗しました：{error}",
    "install.done": "完了しました。実機は {version} で動作し、BotBod設定で再起動します。",

    "manifest.invalid": "マニフェスト検証に失敗しました：{reason}",
    "manifest.missing": "このボード（{board}）向けの書き込み用マニフェストが見つからないため、書き込みは無効化されています。",
    "manifest.nvsProtected": "書き込みをブロックしました：単一の 0x0 統合イメージまたは保護対象 NVS 領域 [0x9000, 0xf000) との重複が検出されたため、ペアリングとWi-Fi設定保護のため中断しました。",

    "stop.cancelled": "何もインストールされていません。実機は引き続き {version} で動作しています。",
    "stop.cancelledUnknown": "何もインストールされていません。実機は引き続き以前のファームウェアで動作しています。",
    "stop.failed": "更新が途中で止まりました。何もインストールされていません。実機は引き続き {version} で動作しています。",
    "stop.failedUnknown": "更新が途中で止まりました。何もインストールされていません。実機は引き続き以前のファームウェアで動作しています。",
    "stop.erased": "更新が途中で止まりました。フラッシュは消去されましたが新しいファームウェアが書かれていないため、再インストールするまで起動しません。",
    "stop.partial": "更新が途中で止まりました。新しいファームウェアは一部しか書き込まれていないため起動しない可能性があります。接続したまま再インストールしてください。",

    "transfer.noTouch": "「完了」と表示されるまで、USBを抜いたり実機に触れたりしないでください。",
    "transfer.wrist": "先に装着型デバイスを手首から外して置いてください。動かすと復帰して更新が止まることがあります。",

    "log.save": "ログを保存",
    "log.note": "問題が起きた場合はログを保存して添付してください。トークンや秘密情報は長さとSHA-256フィンガープリントのみ記録されます。",

    "token.sending": "設定とトークンを実機に送信しています…",
    "token.sent": "完了しました。実機はBotBod認証情報を保存して再起動します。",
    "token.openFailed": "ポートを開けませんでした（{error}）。先にダイアログや他のシリアルモニターを閉じてください。",
    "token.rejected": "実機により無効なデバイストークンと判定されました。",
    "token.storeFailed": "実機にトークンを保存できませんでした（{answer}）。",
    "token.writeTimeout": "シリアル書き込みが停止しました。USBを抜いてポートを解放し、挿し直してやり直してください。",
    "version.writeTimeout": "シリアル書き込みが停止しました。USBを抜いてポートを解放し、挿し直してやり直してください。",
    "token.noAnswer": "実機から応答がありませんでした。対応ファームウェアとコンソールポートを選択したか確認し、改善しない場合はUSBを抜き差ししてください。",

    "already.summary": "インストール済みの場合：設定を送信、またはバージョンを確認",
    "already.note": "対応ファームウェアが動作中の実機向けです。求められたらコンソールポートを選択してください。",
    "already.send": "実機に設定を送信",
    "already.checkVersion": "バージョンを確認",
    "already.holds": "先に下の「デバイス設定」で切断してください。",
    "already.needToken": "先にステップ1で有効なBotBodデバイストークンを入力してください。",

    "version.asking": "実機にバージョンを問い合わせています…",
    "version.none": "実機からバージョンの応答がありませんでした。対応ファームウェアとコンソールポートを確認してください。",
    "version.current": "この実機は {version} で動作しています（{board} 向けの対象バージョンと一致）。",
    "version.other": "この実機は {version} で動作しています。{board} 向けの対象バージョンは {expected} です。",
    "version.noBuild": "この実機は {version} で動作しています。{board} 向けのビルドはありません。",

    "settings.summary": "デバイス設定",
    "settings.intro": "USB経由で画面・音声設定を読み取り変更します。許可された5項目のみを変更し、Wi-Fiや認証情報は変更しません。",
    "settings.connect": "実機に接続",
    "settings.disconnect": "切断する",
    "settings.reload": "再読み込み",

    "setting.brightness": "明るさ",
    "setting.sleep": "自動消灯までの時間",
    "setting.sleepUnit": "秒（0で常時表示）",
    "setting.volume": "スピーカー音量",
    "setting.speaker": "スピーカー",
    "setting.speakerOn": "有効",
    "setting.mic_gain": "マイクゲイン",

    "settings.save": "変更を保存",
    "settings.unsaved": "{count}件の未保存",
    "settings.device": "{board} · {name} · ファームウェア {fw} · Wi-Fi {wifi}",
    "settings.unknown": "不明",
    "settings.all": "デバイスから取得した全Status",
    "settings.reading": "デバイス設定を読み込んでいます…",
    "settings.current": "現在の設定とStatusを読み込みました。",
    "settings.saving": "保存しています…",
    "settings.saved": "保存しました。実機で全ての変更と読み戻しを確認しました。",
    "settings.disconnected": "USB接続を終了しました。",
    "settings.unplugged": "USB接続が切断されました。",
    "settings.talkFailed": "USB通信に失敗しました。ケーブルを確認してやり直してください。",
    "settings.saveFailed": "{setting}の保存に失敗しました：{error}",
    "settings.notSaved": "{setting}：保存できませんでした。",

    "error.KEY": "この設定項目は変更できません。",
    "error.VALUE": "設定値が範囲外または型が不正です。",
    "error.STATUS": "デバイスのStatus形式が不正です。再読み込みしてください。",
    "error.OPEN": "ポートを開けませんでした（{error}）。他のシリアルモニターを閉じてやり直してください。",
    "error.CONNECT_TIMEOUT": "実機から応答がありません。対応ファームウェアとコンソールポートを確認するか、USBを抜き差ししてください。",
    "error.DISCONNECTED": "USB接続が切れました。再接続してください。",
    "error.NOT_CONNECTED": "先に実機を接続してください。",
    "error.TIMEOUT": "応答タイムアウトです。再読み込みして値を確認してください。",
    "error.REJECTED": "実機が設定値を受け付けませんでした。",
    "error.READBACK": "設定の読み戻し値が一致しません。再読み込みして確認してください。",
    "error.CLOSED": "接続を終了しました。",
    "error.CLOSE": "ポートを閉じられませんでした（{error}）。USBを抜き差ししてください。",

    "status.board": "ボード",
    "status.chat": "USBシリアルチャット対応",
    "status.device.name": "デバイス名",
    "status.device.fw": "ファームウェア",
    "status.device.battery": "バッテリー残量（%）",
    "status.device.wifi.on": "Wi-Fi有効",
    "status.device.wifi.state": "Wi-Fi接続状態",
    "status.device.wifi.ssid": "Wi-Fiネットワーク",
    "status.device.wifi.ip": "IPアドレス",
    "status.device.wifi.rssi": "Wi-Fi電波強度（dBm）",
    "status.device.hub.host": "ハブホスト",
    "status.device.hub.vm": "ハブVM",
    "status.device.hub.token": "ハブ認証情報の設定有無",
    "status.device.hub.state": "ハブ接続状態",
    "status.device.link.paired": "ペアリング済み",
    "status.device.link.state": "リンク状態",
    "status.device.volume": "スピーカー音量（%）",
    "status.device.speaker": "スピーカー有効",
    "status.device.mic_gain": "マイクゲイン（dB）",
    "status.device.brightness": "明るさ（%）",
    "status.device.sleep": "自動消灯までの時間（秒）",
    "status.device.last": "直前のコマンド",

    "flash.tooSmall": "このビルドには {needed} MB のフラッシュが必要ですが、このボードには {size} MB しかありません。正しいボードを選択したか確認してください。",
    "flash.unknownSize": "このボードのフラッシュ容量を確認できません（必要容量: {needed} MB）。保護のため書き込みを中止しました。",
    "flash.chipMismatch": "接続されたチップ（{detected}）が対象ビルド（{expected}）と一致しないため、書き込みを中止しました。",

    "footer.boot.before": "ボードが表示されない場合は ",
    "footer.boot.after": " を押しながらUSBを接続してください。",
    "footer.built.before": " ビルド元：",
    "footer.built.after": "",

    "note.botbod-waveshare-s3-175c": "書き込み前にお使いのボードが **1.75C（32 MBフラッシュ）** であることを確認してください。Cが付かない1.75は配線が異なりますが、USBポートの見た目は同じです。",
    "note.botbod-sensecap-watcher": "番号が大きい方の**2番目**の USB Dual_Serial ポートを選択してください（1番目はカメラ用）。書き込みには約4分かかります。固有NVSデータ保護のため、**必ず事前にバックアップし**全消去は行わないでください：`python -m esptool --chip esp32s3 -p PORT read-flash 0x9000 0x32000 nvsfactory.bin`",
    "note.botbod-aipi": "BotBodはAIPIの工場出荷時ファームウェアを上書きします。元に戻せるよう事前にバックアップしてください：`python -m esptool --chip esp32s3 -p PORT read-flash 0 ALL aipi-factory.bin`",
    "note.botbod-m5stack-sticks3": "StickS3は初期状態でUiFlow2がUSBシリアルを無効化しています。初回のみダウンロードモードを有効化してバックアップ後に書き込んでください。以降の更新では不要です。",
    "note.home-assistant-voice": "BotBodはESP32-S3上のESPHomeを上書きします（XMOS側は維持されます）。事前バックアップ：`python -m esptool --chip esp32s3 -p PORT read-flash 0 ALL voice-pe-factory.bin`",
    "note.botbod-m5stack-stopwatch": "BotBodはM5Stack工場出荷時ファームウェアを上書きします。事前バックアップ：`python -m esptool --chip esp32s3 -p PORT read-flash 0 ALL stopwatch-factory.bin`",
    "note.botbod-m5stack-stickc-plus2": "BotBodはM5Stack工場出荷時ファームウェアを上書きします。事前バックアップ：`python -m esptool --chip esp32 -p PORT -b 230400 read-flash 0 0x800000 plus2.bin`",
    "note.botbod-m5stack-core2": "**Core2 v1.0**専用です（v1.1は非対応）。背面シールを確認し、事前にバックアップしてください：`python -m esptool --chip esp32 -p PORT -b 230400 read-flash 0 0x1000000 core2.bin`",
    "note.botbod-waveshare-s3-175": "書き込み前にお使いのボードが**Cが付かない1.75**であることを確認してください。1.75Cとは配線が異なりますが、USBポートの見た目は同じです。",
    "note.botbod-waveshare-s3-216": "BotBodはWaveshare工場出荷時デモを上書きします。事前バックアップ：`python -m esptool --chip esp32s3 -p PORT -b 921600 read-flash 0 0x1000000 waveshare-2.16-factory.bin`",
    "note.reterminal-sticky": "書き込みには約3分かかります。タブを前面に保ってください。Seeed工場出荷時ファームウェアに戻す場合は事前にバックアップしてください：`python -m esptool --chip esp32s3 -p PORT read-flash 0 ALL sticky-factory.bin`",
  }),
});

export const LANGUAGES = SUPPORTED_LANGS;
export const STORAGE_KEY = UI_LANG_STORAGE_KEY;
export const LEGACY_STORAGE_KEYS = DEFAULT_LEGACY_LANG_KEYS;

let current = "en";
export const language = () => current;
export const hasString = (key) => Object.hasOwn(STRINGS.en, key);

// 构造延迟翻译的消息对象，参数支持嵌套消息或普通值。
export const message = (key, params = {}) => ({ key, params });

const isMessage = (value) => value !== null && typeof value === "object" && typeof value.key === "string";

// 将消息对象、错误对象、普通文本或数组渲染为当前语言纯文本。
export function render(value) {
  if (Array.isArray(value)) return value.map(render).filter(Boolean).join(current === "en" ? " " : "");
  if (isMessage(value)) return t(value.key, value.params);
  if (value instanceof Error) return value.message;
  return value == null ? "" : String(value);
}

const translateImpl = createTranslator(STRINGS, "en", {
  getLang: () => current,
  formatParam: (value) => render(value),
});

export function t(key, params = {}) {
  return translateImpl(key, params);
}

// 随页面切换语言动态更新信息的错误类。
export class LocalizedError extends Error {
  constructor(key, params = {}) {
    super();
    this.i18n = message(key, params);
  }

  get message() {
    return t(this.i18n.key, this.i18n.params);
  }
}

// 按统一全栈语言契约探测初始语言：URL ?lang -> 共享存储 -> 旧键平滑迁移 -> 浏览器语言 -> 国际兜底 en。
export function initLanguage({ storage, languages, search } = {}) {
  current = detectInitialLang(DEFAULT_LEGACY_LANG_KEYS, {
    storage: storage === undefined ? null : storage,
    languages: languages === undefined ? [] : languages,
    search: search === undefined ? "" : search,
    defaultLang: "en",
  });
  return current;
}

export function setLanguage(lang, { storage, history, location } = {}) {
  const normalized = tryNormalizeLang(lang);
  if (!normalized) return current;
  current = normalized;
  if (storage !== undefined) {
    persistLang(normalized, { storage });
  }
  syncLangToUrl(normalized, { history, location });
  return current;
}

// 同步更新页面 lang、标题及所有标记元素的纯文本和无障碍属性。
export function translatePage(doc) {
  applyDocumentTranslations(doc, t, {
    prefix: "i18n",
    lang: current,
    titleKey: "page.title",
    langButtonAttr: "data-lang",
  });
}

// 安全渲染带 **加粗** 与 `代码` 标记的板卡说明，禁止解析 HTML 标签。
export function renderRich(el, text) {
  const doc = el.ownerDocument;
  el.replaceChildren(
    ...text.split(/(\*\*[^*]+\*\*|`[^`]+`)/).filter(Boolean).map((part) => {
      const tag = /^\*\*[^*]+\*\*$/.test(part) ? "strong" : /^`[^`]+`$/.test(part) ? "code" : null;
      if (!tag) return doc.createTextNode(part);
      const node = doc.createElement(tag);
      node.textContent = tag === "strong" ? part.slice(2, -2) : part.slice(1, -1);
      return node;
    }),
  );
}
