# BotBod 原创开源视觉资产与唤醒词规范（`firmware/assets/`）

本目录存放完全自主原创的 BotBod 轻量像素形象工具链（`BBPIX01`）、466×466 点对点视网膜局部热区引擎资产管线（`BBHD01`）、真 3D 动画打包与校验工具链（`BBAV01` / `MAVPK01` / `MAVPK02`）及“Hey BotBod”开源唤醒词演进占位。全部自研源码、脚本、资产与文档均遵循 **Apache-2.0** 许可证开源发布，零第三方专有子模块依赖。

## 1. 目录结构

```text
firmware/assets/
├── README.md                    # 本说明文档
├── pixel_pack.py                # 零外部依赖纯 Python BBPIX01 像素打包、往返解码与校验模块
├── generate_avatar.py           # 原创像素形象绘制与安全编译工具（支持防解压炸弹前置门控）
├── validate_pack.py             # BBPIX01 二进制资源包离线校验器与 JSON 输出命令行
├── src/
│   ├── botbod_idle.png          # 128×128 RGBA 确定性生成原创静态源图
│   └── starling/                # 方向 2 Starling 12 张 1024×1024 实体超清状态锚点原图
├── dist/
│   ├── botbod_idle.bbpix        # 默认待机入口包（botbod_64.bbpix 的独立真实字节副本）
│   ├── botbod_64.bbpix          # 64×64 标准 BBPIX01 二进制包
│   ├── botbod_64_preview.png    # 256×256 最近邻放大预览图
│   ├── botbod_96.bbpix          # 96×96 标准 BBPIX01 二进制包
│   ├── botbod_96_preview.png    # 384×384 最近邻放大预览图
│   ├── manifest.json            # 汇总维度、色数、大小、双 CRC32、SHA-256 与相对路径的清单
│   ├── starling_fluff_466.bbhd  # 466×466 @ 30fps 13 层零接缝 BBHD01 视网膜热区包
│   ├── starling_fluff_hd.mav    # 320×320 @ 16fps 高清 6 态（164 帧）动画包
│   └── bod_capsule_3d.mav       # 240×240 @ 20fps 完整 6 态（296 帧）真 3D 动画包
├── avatar3d/
│   ├── pack_bbhd.py             # Starling 466×466@30fps 13 层零接缝 BBHD01 打包与真机同源 C11 预览器
│   ├── render_starling.py       # Starling 离线全帧微表情与弹性网格参考合成器
│   ├── render_bod_capsule.py    # Blender 5.x (Cycles Metal + AgX) 胶囊灵体 6 态 3D 渲染器
│   ├── pack_mav.py              # 非 GPL（libopenh264 / h264_videotoolbox）BBAV01/MAV 打包与预览导出
│   └── validate_mav.py          # BBAV01/MAV 四重 CRC32、分帧时长与纯 Python SPS 比特流校验器
├── wakeword/
│   ├── README.md                # “Hey BotBod”开源唤醒词演进规划
│   └── wakeword_spec.json       # 声学前端与 ExecuTorch 运行时接口契约占位
└── tests/
    ├── test_assets.py           # 像素形象、BBPIX01 往返解码、安全门控与唤醒词规范单测
    └── test_avatar3d.py         # BBHD01 / BBAV01 / MAV 正反例、SPS 深检与非 GPL 白名单单测
```

> **重要约定**：`dist/botbod_idle.bbpix` 为独立写入的真实文件副本，严禁使用符号链接；整套视觉资产管线 100% 自主实现，仅依赖 Python 标准库、Pillow 与系统非 GPL 编码工具。

## 2. 原创像素形象与 `BBPIX01` 格式规格

- **视觉定位**：BotBod“小搭档”机械友伴徽章像素形象，采用深海军青轮廓描边、科技蓝渐变机身、暗夜护目镜（显式包含可见纯黑像素，验证黑色在格式中属于普通色板色而非透明键）、琥珀金电子笑眼、柔和微笑弧光、顶部能量天线灯以及底部半透明投影光晕（验证独立 8 位透明通道的局部混合渲染），四周保持严格透明背景。
- **二进制格式约束**：
  - 魔数固定为 `BBPIX01\0`（8 字节），头部总长固定为 64 字节小端序结构；
  - `flags == 0`、`capabilities == 15`（启用设备端通用呼吸缩放、上下浮动、点击弹跳与状态微着色）；
  - 调色板上限 64 色（默认 24 色以内，RGB565 小端序存储）；
  - 总字节数不超过 `65536` 字节，且严格等于 `64 + 2 * palette_count + 2 * width * height`；
  - 配备载荷与头部双 IEEE CRC32 校验、SHA-256 指纹、至少一个非零透明像素、全部像素索引严格小于 `palette_count`，并支持完整往返解码验证。

## 3. 像素形象生成与校验命令

在仓库根目录执行以下命令：

### 生成默认原创像素资源集

```bash
.venv/bin/python firmware/assets/generate_avatar.py
```

### 转换自定义静态图像

工具前置了严格的输入安全门控：仅接收普通静态 `PNG`/`JPEG`/`WEBP` 文件，限制文件大小不超过 `2 MiB`，并在解压缩像素前校验尺寸满足 `1 <= w, h <= 2048` 且 `w * h <= 4,194,304`，拦截高分辨率解压炸弹。

```bash
.venv/bin/python firmware/assets/generate_avatar.py \
  --input path/to/input.png \
  --output path/to/output.bbpix \
  --profile 64 \
  --colors 24 \
  --preview path/to/preview.png \
  --manifest path/to/manifest.json
```

### 离线校验二进制像素包

```bash
# 不传参数时默认校验 dist/botbod_{idle,64,96}.bbpix
.venv/bin/python firmware/assets/validate_pack.py

# 也可显式传入一个或多个待检路径
.venv/bin/python firmware/assets/validate_pack.py \
  firmware/assets/dist/botbod_idle.bbpix \
  firmware/assets/dist/botbod_64.bbpix \
  firmware/assets/dist/botbod_96.bbpix
```

### 运行离线单元测试

```bash
.venv/bin/pytest firmware/assets/tests/test_assets.py -v
```

## 4. 真 3D 与 466×466 点对点 30 FPS 局部热区引擎（`avatar3d/`、`BBHD01` 与 `BBAV01` / `MAV`）

面向微雪 1.75C（`466×466` 圆形 AMOLED、8 MB 八线 PSRAM）等带 PSRAM 的 ESP32-S3/S31/P4 设备，本仓库提供了 100% 原创开源、零 GPL 依赖的离线动画与局部热区打包校验工具链，固件内置双旗舰角色并支持串口及多智能体零泄漏热切换：

1. **旗舰默认角色：微绒小精灵 Starling（`starling-fluff`，`466×466 @ 30fps` 点对点视网膜 `BBHD01` 局部热区引擎）**
   - 彻底打破 ESP32-S3 全屏 H.264 软解 7–15 FPS 的算力瓶颈：将 2 张 `466×466` 超清基准底图（标准待机 + 高翘右耳倾听）与 11 张预融合紧致微表情热区（总计 13 层，全部热区四边边界色差 `< 0.21 / 255` 实现绝对零接缝）以高质量不透明静态 WebP 打包为 `starling_fluff_466.bbhd`（全包仅约 `228 KB`）；
   - `pack_bbhd.py` 直接绑定纯自主固件引擎 `firmware/botbod-esp32/components/botbod_bbhd/src/botbod_bbhd_engine.c`；
   - 设备启动时借用固件内置无 GPL `libwebp` 一次性预解压驻留至 8 MB 八线 PSRAM（连同乒乓双缓冲总计仅约 `2.71 MB`），运行期仅对脏矩形做最小化按行 `memcpy` 复原与热区覆写，并实时叠加 30 FPS 星核呼吸辉光、实时音频能量对口型、旋转双层琥珀金魔法星环、绽放星尘与点对点整数行呼吸起伏；通话/倾听期全程 30 FPS 不断帧。
2. **经典内置热切角色：胶囊灵体 Bod（`bod-capsule`，`240×240 @ 20fps`）**
   - 保留 Blender 5.x (Cycles Metal) 全程序化 296 帧真 3D 胶囊灵体动画包，可通过串口 `>avatar.motion.select=bod-capsule` 或智能体绑定随时热切换；
   - `pack_mav.py` 与 `validate_mav.py` 全面支持自主 `BBAV01` 与兼容既有 `MAVPK01` / `MAVPK02` 容器头，纯 Python 完成四重 CRC32、分帧时长、Annex-B NAL 与 H.264 SPS 分辨率及单参考帧完整性核验。

### 六大标准剪辑映射（Starling 旗舰微绒生命体）

- `0: idle`（32 帧循环）：治愈微笑呼吸波动、3 阶真睫毛自然眨眼、垂耳二阶相位滞后轻摆、头顶奶油卷毛弹性微颤、耳内星尘微明灭与星核温和呼吸暖光；
- `1: waking`（24 帧循环）：右耳灵动高翘侧耳倾听与微颤展露耳内星尘、头部轻歪、清澈高亮冰青星核声波脉冲；
- `2: working`（28 帧循环）：凝眸左上/右上思索顾盼并穿插柔和眨眼、冰蓝紫罗兰螺旋星云核脉冲与细腻星尘缓缓上升；
- `3: making_something`（28 帧循环）：3 态说话口型（闭嘴微笑 / 小圆嘴 / 开心开口露粉嫩小舌尖与深酒窝）配合温柔点头与双耳律动；
- `4: waiting_for_subagents`（28 帧循环）：高危审批安全护主态，软萌小眉头认真蹙起、瞳孔映出琥珀金星辉、胸前星核化作璀璨琥珀金并展开旋转呼吸几何星光护盾；
- `5: milestone_level_up`（24 帧单次）：审批通过或轻拍开心庆祝，蓄力轻跃进入弯月笑眼灿烂大笑、暖金冰青星尘璀璨绽放，播完无缝落回 `idle`。

### 离线渲染、打包与纯自主比特流校验命令

```bash
# 1. 打包旗舰 466×466 @ 30fps 13 层零接缝 BBHD01 热区包并用真机同源 C11 引擎导出 MP4/GIF/圆屏总览
.venv/bin/python firmware/assets/avatar3d/pack_bbhd.py

# 2. 使用 Blender 5.x (Cycles Metal) 渲染胶囊灵体 Bod 6 态 480×480 母帧并打包动画包
/Applications/Blender.app/Contents/MacOS/Blender --background --factory-startup --python-exit-code 1 \
  --python firmware/assets/avatar3d/render_bod_capsule.py -- \
  --out-dir firmware/assets/build/bod_v2_full --resolution 480 --samples 48
.venv/bin/python firmware/assets/avatar3d/pack_mav.py \
  --frames-dir firmware/assets/build/bod_v2_full/frames \
  --out-dir firmware/assets/dist \
  --pack-id bod-capsule --stem bod_capsule_3d --edge 240 --fps 20 --bitrate-kbps 500

# 3. 单独执行纯 Python 容器与 SPS 比特流完整性深度校验
.venv/bin/python firmware/assets/avatar3d/validate_mav.py --verify-stream

# 4. 运行视觉资产目录全套离线单元测试
.venv/bin/pytest firmware/assets -v
```

## 5. 唤醒词占位说明

唤醒词演进规范与占位定义位于 `firmware/assets/wakeword/`。当前固件构建与配置保持默认关闭（`CONFIG_BOTBOD_WAKEWORD_ENABLE=n`），待后续开源语料与“Hey BotBod”自研模型完备后再按既定契约独立推进。

## 6. 开源许可证

本目录下所有文件均依据根目录 `LICENSE` 中的 **Apache-2.0** 许可证条款发布。
