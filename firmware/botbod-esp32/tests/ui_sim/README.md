# BotBod 界面预览器（主机侧 LVGL 渲染）

在电脑上把固件的界面源码原样编译成主机程序，逐个场景渲染 466x466 圆屏画面并导出 PNG 效果图。
改完界面不用烧录真机，一两秒就能看到每一页长什么样。

## 一键运行

在仓库根目录执行：

```sh
.venv/bin/python firmware/botbod-esp32/tests/ui_sim/build_and_render.py
```

首次运行会把 LVGL 的 463 个源文件全部编译一遍（16 核机器上几秒到十几秒），之后只要 LVGL 源码、
`lv_conf.h` 和编译参数没变就直接沿用缓存，一次“改界面、看效果”大约一两秒。

只依赖本机已有的东西：系统自带的 `cc`、`ar`、`nm`，以及仓库虚拟环境里的 Pillow 与 numpy。全程不联网。

## 产物

全部写到 `firmware/botbod-esp32/build/ui_sim/`（已被版本管理忽略）：

| 路径 | 内容 |
| --- | --- |
| `overview.png` | 总览图：本次渲染的全部场景拼在一起，每格下方标注场景名与中文说明 |
| `png/<场景名>_round.png` | 圆形遮罩图：放大 2 倍，圆外涂成纯黑，最接近真机圆屏上看到的样子 |
| `png/<场景名>.png` | 方形原图：466x466，与帧缓冲逐像素对应，核对像素细节时用 |
| `frames/<场景名>.rgb565` | 原始帧：RGB565，小端，每像素两字节，没有文件头 |
| `logs/<场景名>.log` | 该场景运行时的全部警告与报错 |
| `ui_sim` | 预览器可执行文件（`--sanitize` 时另有 `ui_sim_san`） |
| `liblvgl.a`、`lvgl_obj/`、`lvgl_cache.json` | LVGL 静态库、目标文件与增量缓存清单 |
| `obj/`、`canvas_466x466.rgb565`、`lv_conf_probe.c` | 界面侧目标文件、形象画布、配置比较用的探测文件 |

## 场景

| 场景名 | 画面 |
| --- | --- |
| `home` | 主页：形象、顶部的活跃智能体胶囊、字幕条、“设置中心”按钮 |
| `home_en` | 英文界面的主页 |
| `home_toast` | 主页顶部弹出 Toast “扬声器已静音” |
| `settings` | 设置页顶部 |
| `settings_mid` | 设置页滚动到一半 |
| `settings_end` | 设置页滚动到底 |
| `settings_en` | 英文界面的设置页顶部 |
| `bots` | 智能体与设备页顶部：四个智能体，第二个为活跃项 |
| `bots_end` | 智能体与设备页滚动到底 |
| `approval` | 高危审批浮层：两个选项，倒计时 45 秒 |
| `approval_en` | 英文界面的高危审批浮层 |
| `swipe_mid` | 手指按住从主页向设置页横滑到一半的中间帧 |

每个场景独占一个进程，流程固定：

1. 按真机 `app_main` 的顺序初始化界面；
2. 模拟时钟推进 200 毫秒后注入智能体清单（模拟连上中枢后收到的列表），再推进 600 毫秒；
3. 执行场景动作（切页、滚动、弹 Toast、入队审批、模拟触摸等）；
4. 再推进一段“落定时间”让动画走完，缺省 1200 毫秒；`home_toast` 为 600 毫秒，
   `swipe_mid` 为 160 毫秒；
5. 强制刷新一帧，检查缺字，把帧缓冲写到文件。

“推进时间”指循环执行：模拟时钟加 16 毫秒，调用一次 `lv_timer_handler()`。
LVGL 的节拍与 `esp_timer_get_time()` 用的是同一个模拟时钟，所以同一份源码每次渲染的结果逐字节相同。

## 常用选项

| 选项 | 作用 |
| --- | --- |
| `--scenes home,settings` | 只渲染指定场景；此时总览图里也只有这几个场景 |
| `--list-scenes` | 构建后列出全部场景 |
| `--build-only` | 只构建不渲染，可以用来检查界面源码在主机上能否编译通过 |
| `--clean` | 删除整个产物目录后从头全量构建 |
| `--sanitize` | 界面侧代码打开地址检查与未定义行为检查，用来排查越界、释放后使用等内存错误 |
| `--strict` | 出现缺字、LVGL 错误日志或自动空桩时返回非零退出码，适合放进自动检查 |
| `--no-auto-stub` | 缺桩时直接报错，不用自动生成的空桩顶替 |
| `--verbose` | 打印编译命令、固件“信息”级日志与桩调用跟踪 |
| `--round-scale 1` | 圆形遮罩图的放大倍数，1 到 4，缺省 2 |
| `--avatar-image 路径` | 换一张图片当主页形象，缺省用 `firmware/assets/src/starling/master.jpg` |
| `--std gnu17` | 换 C 语言标准，缺省 `gnu23`，与固件一致 |
| `--jobs 8`、`--cc clang` | 并行编译的进程数、指定编译器 |

任何一步失败都会打印中文说明并返回非零退出码；编译器与链接器的报错原文一字不改地照转。

可执行文件也可以单独运行，方便调试某一个场景：

```sh
cd firmware/botbod-esp32/build/ui_sim
./ui_sim --scene approval --out /tmp/approval.ppm --canvas canvas_466x466.rgb565 --verbose
./ui_sim --scene swipe_mid --out /tmp/swipe.ppm --canvas canvas_466x466.rgb565 --settle-ms 400
```

输出路径以 `.ppm` 结尾时直接写成可以用看图软件打开的 PPM 图片，否则写原始 RGB565。
`--settle-ms` 覆盖落定时间，可以用来截取动画的中间帧；`--lang zh|en` 覆盖场景自带的界面语言。

## 目录里有什么

| 文件 | 作用 |
| --- | --- |
| `build_and_render.py` | 一键构建并出图 |
| `sim_main.c` | 驱动程序：模拟时钟、显示与触摸、全部桩实现、场景表、缺字检查、帧输出 |
| `lv_conf.h` | 预览器专用的 LVGL 配置，取值与固件的 `sdkconfig` 对齐 |
| `stubs/` | 固件平台头文件的最小桩（ESP-IDF 与 FreeRTOS） |

编译进预览器的固件源码按通配规则自动收集，界面拆成多个文件、新增图标或字库都不用改脚本：

- `main/botbod_ui_*.c`
- `main/botbod_font_*.c`
- `components/botbod_core/src/botbod_ui_core.c`

界面侧源文件每次都重新编译。只在真机上才有意义的源文件不要用这两个前缀命名。
界面如果用到了 `components/botbod_core/src/` 下其它源文件里的函数，把那个文件加进
`build_and_render.py` 的 `collect_ui_sources` 即可，不必写桩。

## 如何新增场景

打开 `sim_main.c` 的第五部分，写一个场景动作函数，再往场景表 `k_scenes` 里加一行即可，
构建脚本会自动发现新场景。例如预览“断网时的智能体与设备页”：

```c
/* 断网时的智能体与设备页 */
static void scene_bots_offline(void) {
    s_wifi_connected = false;
    s_ws_connected = false;
    botbod_ui_menu_sync_settings();
    sim_goto_page(SIM_PAGE_BOTS, false);
}
```

```c
    {"bots_offline", "断网时的智能体与设备页", false, scene_bots_offline, SIM_SETTLE_MS},
```

场景表每一行依次是：场景名、中文说明、是否英文界面、动作函数、动作之后的落定时间（毫秒）。

动作函数里可以用的东西：

| 写法 | 作用 |
| --- | --- |
| `sim_goto_page(页序号, 是否带动画)` | 切页；页序号 `SIM_PAGE_HOME`、`SIM_PAGE_SETTINGS`、`SIM_PAGE_BOTS` |
| `sim_scroll_page_to(页序号, 纵向位置, 是否带动画)` | 滚动某一页的列表；传 `SIM_SCROLL_TO_END` 表示滚到底 |
| `sim_page_scroll_max(页序号)` | 这一页最多能滚多少像素 |
| `sim_advance(毫秒)` | 推进模拟时钟 |
| `sim_touch_tap(x, y)` | 在屏幕坐标上点一下 |
| `sim_touch_drag(x0, y0, x1, y1, 步数, 结束时是否松手)` | 匀速拖动；不松手可以截取拖动的中间帧 |
| `sim_touch_press`、`sim_touch_move`、`sim_touch_release` | 自己组合更复杂的手势 |
| 修改第三部分开头的状态变量 | 例如 `s_brightness_pct`、`s_wifi_connected`、`s_dnd_enabled`；改完调用 `botbod_ui_menu_sync_settings()` 让界面重新读取 |
| 直接调用界面核心接口 | 例如 `botbod_ui_show_toast`、`botbod_ui_enqueue_approval`、`botbod_ui_update_bots`、`botbod_app_show_subtitle` |

场景里的中文文案只能用界面字库已经收录的字。字库只有几百个汉字，随手写的名字很容易缺字；
截帧前的缺字检查会把缺的字和所在文本报出来。

## 如何补桩

预览器用桩代替真机上的板级驱动、网络、形象引擎与应用状态。界面源码依赖变了，按下面三种情况处理。

**一、头文件里新增了函数声明**（`main/board_hal.h`、`main/botbod_app_shared.h`、`main/botbod_disp.h` 等）

到 `sim_main.c` 的第三部分，按头文件分组找到对应位置补一个实现。需要状态的，在第三部分开头
“桩的可变状态”里加变量；语义尽量照搬 `main/app_main.c` 与板级实现里的真实逻辑。

不用靠人眼找漏：构建脚本每次都会读出界面源码实际包含的全部工程头文件，解析里面声明的函数，
再和已有的实现逐个核对，结果只有三种：

- 全部有实现：打印一行“桩覆盖核对……全部有实现”；
- 有函数声明了、界面源码也调用了，但没有桩：缺省用自动生成的空桩顶替（什么也不做并返回 0），
  预览照常出图，同时打印警告列出函数名。空桩的行为多半与真机不同，例如“加锁”返回 0 等于加锁失败，
  所以请尽快补上正式的桩。加 `--no-auto-stub` 则直接报错；
- 有函数声明了但界面源码暂时没有调用，或者 `sim_main.c` 里有桩但头文件中已经没有声明：只打印提示。

**二、界面源码包含了新的固件平台头文件**（ESP-IDF、FreeRTOS、驱动）

编译会报“找不到头文件”。在 `stubs/` 下新增一个同名文件（带子目录的照原样建目录，例如
`stubs/driver/gpio.h`），里面只放界面用得到的类型、宏和空操作的内联函数。现有的桩可以直接照着写。

**三、头文件里的声明改了名字或参数**

`sim_main.c` 会报类型冲突或找不到函数，按最新的头文件改对应的桩即可。预览器的驱动自己依赖
这几个界面接口，它们变了也要同步：`botbod_ui_menu_init`、`botbod_ui_menu_set_subtitle`、
`botbod_ui_menu_sync_settings`。

桩的缺省状态：亮度 80、音量 75、扬声器开、麦克风增益 24 dB、免打扰关、自动熄屏 300 秒、
界面语言中文（英文场景为英文）、形象包 `starling-fluff`、节点 `bb-175c-a1b2c3`、
固件版本取自 `version.txt`、Wi-Fi 已连接、中枢在线、中枢地址 `wss://hub.botbod.local:8080/bbp`。

## 切页与滚动对界面源码的要求

场景要切页、滚动列表，有两种做法，由预处理宏自动选择：

- **界面源码提供调试接口（推荐）**：在 `main/botbod_app_shared.h` 里定义宏
  `BOTBOD_UI_HAS_DEBUG_API`，并实现下面两个函数，预览器就不再依赖对象树的具体结构：

  ```c
  void botbod_ui_menu_debug_goto_page(int page_index, bool animated);   /* 0 主页，1 设置，2 智能体与设备 */
  void botbod_ui_menu_debug_scroll_to(int page_index, int scroll_y, bool animated); /* 传很大的值表示滚到底 */
  ```

- **没有调试接口时的回退做法**：预览器直接操作 LVGL 对象树，约定是当前屏幕的第 0 个子对象是
  tileview，三页横向排列；每一页的第 0 个子对象是可以纵向滚动的列表。不符合约定时会先在对象树里
  搜索 tileview 和内容超出自身高度的可滚动对象；找不到 tileview 就报错并提示改用调试接口，
  找不到可滚动的列表则打印警告并跳过这一次滚动。

`swipe_mid` 走的是真实的触摸拖动，不依赖上面任何一种。

## 与固件的 LVGL 配置保持一致

`lv_conf.h` 的取值与固件 `sdkconfig` 里 `CONFIG_LV_` 开头的配置对齐，只有三处不跟随固件：
固定不用操作系统适配、打开警告级日志、保留两项断言，都不影响渲染结果，文件开头有说明。

固件改了 LVGL 配置以后，构建脚本每次运行都会把两边同名的开关与整数配置项逐项比较，
发现不一致就打印警告并列出具体的项，照着改 `lv_conf.h` 即可（改完 LVGL 会自动整库重编）。
“多选一”的配置（默认字体、色深的选择、内存分配方式等）不在自动比较的范围内，改了要人工同步。

## 已知限制

- **形象是一张静态图。** 形象渲染的桩不修改画布，也不报告脏区；表情、眨眼、口型这些动画看不到。
- **不模拟实体按键、音频和网络。** BOOT、PWR 两个按键没有事件；网络状态是桩里的固定值。
- **只有一个线程。** 显示锁永远立即成功，`vTaskDelay` 不会推进模拟时钟，`xTaskCreate` 不会真的运行任务；
  线程竞争、锁顺序这类问题在预览器里暴露不出来，界面逻辑如果依赖自己创建的任务也不会工作。
- **时间是模拟的。** 帧率、卡顿、撕裂、刷屏耗时都评估不了，这些只能上真机看。
- **颜色只是近似。** PNG 是把 RGB565 按位扩展成 8 位得到的；真机是 AMOLED 屏，色彩与亮度观感会有差别。
  圆形遮罩只是几何裁切。
- **缺字会如实显示成方框。** 字库没有的字在预览图和真机上都是占位方框，预览器会报警告。
  中枢下发的智能体名字、审批标题等任意文本在真机上同样有缺字的风险。
- **`botbod_disp.h` 的桩不经编译器核对签名。** 这个头文件属于真机的屏幕传输链路，接口还在调整，
  `sim_main.c` 特意不包含它、只按函数名提供桩；函数增删由构建脚本的核对来提示。
- **自动空桩只是应急手段。** 它忽略参数并返回 0，按值返回结构体的函数不适用。
- **调试接口那条路径只用测试替身验证过。** 界面源码目前还没有提供这两个接口，
  预览器现在实际走的是对象树回退做法。
- **只在 macOS（苹果芯片，系统自带的 clang）上验证过。** 主机编译器与固件工具链不同，
  依赖未定义行为或浮点细节的代码，两边的结果有可能不一样。
- **同一时间只能跑一个实例。** 产物目录是固定的，两个实例同时运行会互相覆盖。
