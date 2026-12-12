#!/usr/bin/env python3
# Copyright 2026 BotBod Contributors
# SPDX-License-Identifier: Apache-2.0
"""BotBod ESP32-S3 圆屏界面 Muse Charm 风格 4-bpp 压缩全量中文字库 + 8-bpp 大字时钟生成器。

说明：
- 对标 Muse Charm 实机现代几何无衬线排版：拉丁字母与数字采用平切方头几何无衬线（默认
  SFNS 可变字体，按字号匹配视觉尺寸轴并设置字重 460/530/610/650/580），中文采用
  PingFang SC Regular/Medium/Semibold，1:1 等号基线对齐。
- 16 / 18 / 22 px 中文字库收录全量 GB2312 一级常用汉字（3,755 字）+ 现代高频二级汉字
  + 全量固件源码中文字符 + 完整中英文标点与常用符号，采用 4-bpp（16 级平滑抗锯齿四舍五入
  量化）+ LVGL 9 原生无损 RLE+XOR 压缩，兼顾印刷级锐利画质与 4 MB OTA 分区健康余量。
- 28 px 大标题字库采用 4-bpp RLE+XOR 压缩并配置 .fallback = &botbod_font_zh_22 兜底，
  绝不出现缺字方块；40 px 时钟数字保持 8-bpp 零拷贝静态位图。
"""

from __future__ import annotations

import argparse
import glob
import re
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

REPO_ROOT = Path(__file__).resolve().parents[3]
ESP32_DIR = REPO_ROOT / "firmware" / "botbod-esp32"

DEFAULT_LATIN_CANDIDATES = (
    Path("/System/Library/Fonts/SFNS.ttf"),
    Path("/System/Library/Fonts/HelveticaNeue.ttc"),
)

DEFAULT_CJK_CANDIDATES = (
    Path("/System/Library/Fonts/PingFang.ttc"),
    Path("/System/Library/Fonts/Supplemental/PingFang.ttc"),
)

SOURCE_GLOBS = (
    ESP32_DIR / "main" / "botbod_ui_menu.c",
    ESP32_DIR / "main" / "botbod_i18n.c",
    ESP32_DIR / "main" / "botbod_disp.c",
    ESP32_DIR / "main" / "app_main.c",
    ESP32_DIR / "main" / "botbod_net_bbp.c",
    ESP32_DIR / "main" / "botbod_wardrobe.c",
    ESP32_DIR / "components" / "botbod_core" / "src" / "botbod_ui_core.c",
)

# 常用中文标点、状态符号与高频交互/设置/个性化主题/高危审批/运维/设备汉字补充集
EXTRA_ZH_CHARS = (
    "·•○●◆◇▲△▼▽■□▪▫—…℃°±×÷→←↑↓✓✗★☆～￥€£"
    "，。！？、：；“”‘’（）【】《》「」『』〈〉〔〕—…·"
    "一二三四五六七八九十零百千万亿上下左右中大小多少长短高低开关"
    "是否好坏新旧快慢冷热明暗强弱轻重真假对错有无在到从向给被把让"
    "我你他她它我们你们他们这那哪谁什么怎么为什么多少几点哪里时候"
    "今天明天昨天现在刚才马上已经正在将要可以能够应该必须需要想要"
    "请谢谢对不起没关系不客气再见你好欢迎早安晚安辛苦加油收到明白"
    "设备设置系统信息版本固件硬件型号序列号节点地址状态连接断开在线"
    "离线重试等待加载完成成功失败错误警告提示通知消息卡片审批确认"
    "允许拒绝取消确定返回继续开始停止暂停播放录音说话倾听聆听思考工作"
    "待机休眠唤醒自动手动定时亮度音量静音扬声器麦克风增益免打扰夜间"
    "屏幕显示画面图像形象外观像素超清高清星椋鸟切换选择默认自定义"
    "语言简体中文英文智能体助手伙伴伴侣对话语音文字字幕输入输出模式"
    "网络无线路由信号强度密码口令配网绑定解绑解除配对令牌凭证刷新"
    "安全隐私保护校验加密解密审计日志记录存储空间内存电量充电电池"
    "重启关机恢复出厂重置更新升级下载安装点击长按短按双击滑动左右"
    "高危中危低危风险操作执行倒计时秒分钟小时天周月年温度湿度时间日期天气"
    "查询搜索阅读总结翻译编写代码文档邮件日程提醒闹钟音乐视频照片"
    "开启关闭调整调节当前活跃不可用未配网已配网已连接未连接正在连"
    "接中请稍候按键触摸圆屏主页菜单中心列表详情更多帮助关于退出"
    "频率高频试运行保留回退常规极速流畅花屏异常超时生效帧率微雪"
    # Muse Charm 个性化主题、快捷面板、历史对话、录音笔记与滑动确认高频汉字
    "个性化主题配色风格定制外观琥珀金紫罗兰晴空冰蓝珊瑚粉翡翠绿雾银灰"
    "常亮永不息屏监听点按保持本机电源重新启动清除所有凭证轻触拖调节"
    "收音灵敏度扬声播报静默保护轮播动效圆润精灵活体电影快捷面板历史"
    "气泡笔记翻转控录就绪进行中已保存向右滑取消清晰正常同步检查链块"
    "届帮晚排评提览畅稳顺效析"
    # 高危审批、运维指令、金融支付、交易订单、代码仓库与权限审计高频汉字
    "删除生产数据库命令重启服务银行转账购买订单项目仓库支付扣款金额元角"
    "分余户卡密钥权限授权批准驳回终止销毁格式化清空覆盖修改替换移"
    "动复制导出导入上传发布部署构建编译测试运维监控报警故障备份还"
    "原迁移同步拉取推送合并提交分支标签脚本终端进程端口域名证书防"
    "火墙代理客户访问登录注册账号用户管理员角色策略规则白黑拦截放"
    "查看审核签名验证码短信电话聊天群友联系人私公司部门团队会议任"
    "计划进度报告方案合同发票税费退货物流快递收寄商品价格折扣优惠"
    "券积分会员续费订阅暂缓延后稍立即永久临时全部局部指定随机强制"
    "紧急严重普通轻微危险警示注意建议说明原因结果影响范围参数配置"
    "环境变量路径目录文件夹表格字段索引缓存队列线程磁盘容量占用剩"
    "速度延迟丢包超载崩溃死锁泄漏攻击漏洞补丁修复优化降级回滚热点"
    "回复播报"
    # 日常交互与高危审批高频虚词、动词、风控与事务词汇
    "的了着过得地之吗呢吧啊哦嗯哈呀嘛涉及处理仅先只再仍但却若且而"
    "此该本其各每某另外内前后间并为由按据经需须勿阻跳略忽弃撤销退"
    "终结束尚然即免防导致造成产生触发引起核验扫描追踪溯源钱包款项"
    "交易付费收买卖家数量额度提现充值消费账单签署协议条款风控冻结"
    "封禁踢举报投诉申工客反馈评价标记归档清理擦除抹分区挂载卸载烧"
    "刷机恢复享送接论赞藏邀加散委托管会打废效期推迟搁置激活锁定解"
    "联准诊断排查定位调压采样统计析汇总比筛选序组聚找匹配滤截拼拆"
    "脱敏匿伪装模拟仿真演示印图降噪均衡混识别朗听润色改扩摘炼归纳"
    "推理算估测规划度跟进催办督线灰熔流建释放回收初始变更订完善纠"
    "偏固隔离沙箱镜像集群实例副本主表行列键段视器事务脏幻慢池雪崩"
    "击穿透倾斜拥塞积抖幂补偿平冲结算入采招竞约履违赔保险贷款借还"
    "利息率汇税佣手续押尾赊欠折摊润营毛净资负债益股份红增减持质割"
    "仓爆止损盈市盘涨跌牌融券"
)

# 补齐日常现代中文高频二级汉字（一线地名如深圳/东莞、语气拟声、生活美食、科技工程与常用人名）
EXTRA_MODERN_ZH_CHARS = (
    "圳莞汕湛榕沪渝粤浙闽琼皖赣豫鄂湘黔滇陕甘宁疆藏辽吉黑蒙冀晋鲁苏港澳厦杭甬蓉昆筑邕桂"
    "嗯哦哈哇嘿喵哒啦呗喔咱咋啥怼抠撸逛遛聊炫酷赞晒刷秒爆坑搞盯蹭嗨萌呆棒爽稳啰嗦嘛嘞噢哟"
    "咦唉哎哼嘟嘀咔嚓咚哗啪咪汪鸭鹅鹤椋琥珀翡翠柠檬樱莓葡萄榴莲柚橘橙咖啡饺馄饨粥糕饼糖醋"
    "辣椒蒜葱姜酱奶虾蟹狐鲸豚蝶蜂蝉萤穹岚曜凛曦澈汐梓轩涵萱怡琪睿昊楷瑾瑜瑶璇琳琦雯婧婷嫣"
    "妍媛婕娅娜妮薇芙茉莉蔷薰琉璃璀璨熠煜烨炜焕烁炽焱淼鑫磊弈帧阈滞耦硅锂钛钴镍铬锰锌铝锡"
    "汞铂钯氢氧碳氮磷硫氯溴碘氟氩氦氖氪氙熵弧弦噪馈嵌芯焊屏触滑钮槽栈堆锁链址码符串栏框徽"
    "警危批裁溯凭令绑枢域协密钥校敏脱匿伪仿"
)

TITLE_28_ZH_CHARS = (
    "·设备设置智能体与首页主页状态个性化外观连接电源重启置确认滑向右取消"
    "历史对话语音录音笔记关于本机显示声音衣橱穿搭变装配饰"
)
CLOCK_40_CHARS = " 0123456789:"


def collect_gb2312_level1() -> list[str]:
    """按国标 GB2312-80 提取第 16～55 区全部 3,755 个一级常用汉字。"""
    chars: list[str] = []
    for qu in range(16, 56):
        for wei in range(1, 95):
            raw = bytes([0xA0 + qu, 0xA0 + wei])
            try:
                chars.append(raw.decode("gb2312"))
            except UnicodeDecodeError:
                pass
    if len(chars) != 3755:
        raise RuntimeError(f"GB2312 一级汉字数量异常: {len(chars)} != 3755")
    return chars


def collect_charset() -> list[int]:
    """收集全部 ASCII + GB2312 一级汉字(3,755) + 现代高频字 + 固件源码字符串 + 标点并去重排序。"""
    chars: set[str] = {chr(cp) for cp in range(0x20, 0x7F)}
    chars.update(collect_gb2312_level1())
    for ch in EXTRA_ZH_CHARS:
        if ord(ch) >= 0x20:
            chars.add(ch)
    for ch in EXTRA_MODERN_ZH_CHARS:
        if ord(ch) >= 0x20:
            chars.add(ch)
    for src in SOURCE_GLOBS:
        if not src.is_file():
            continue
        txt = src.read_text(encoding="utf-8")
        txt = re.sub(r"/\*.*?\*/", "", txt, flags=re.S)
        txt = re.sub(r"//.*", "", txt)
        for m in re.finditer(r'"((?:[^"\\]|\\.)*)"', txt):
            for ch in m.group(1):
                if ord(ch) >= 0x20:
                    chars.add(ch)
    return sorted(ord(c) for c in chars if 0x20 <= ord(c) <= 0xFFFF)


def collect_title_28_charset() -> list[int]:
    """收集 28 px 大标题专用精简字符集（ASCII 全集 + 主标题与滑动确认汉字）。"""
    chars: set[str] = {chr(cp) for cp in range(0x20, 0x7F)}
    for ch in TITLE_28_ZH_CHARS:
        if ord(ch) >= 0x20:
            chars.add(ch)
    return sorted(ord(c) for c in chars if 0x20 <= ord(c) <= 0xFFFF)


class _BitWriter:
    """MSB 优先位流写入器（与 LVGL 9 lv_font_fmt_txt.c get_bits 严格对齐）。"""

    def __init__(self) -> None:
        self.buf = bytearray()
        self.cur = 0
        self.nbits = 0

    def write(self, val: int, bits: int) -> None:
        for i in range(bits - 1, -1, -1):
            self.cur = (self.cur << 1) | ((val >> i) & 1)
            self.nbits += 1
            if self.nbits == 8:
                self.buf.append(self.cur)
                self.cur = 0
                self.nbits = 0

    def finish(self) -> bytes:
        if self.nbits:
            self.buf.append(self.cur << (8 - self.nbits))
            self.cur = 0
            self.nbits = 0
        return bytes(self.buf)


def rle_encode_lvgl(pixels: list[int], bpp: int) -> bytes:
    """按 LVGL 9 lv_font_fmt_txt.c rle_next() 协议执行无损位流压缩。"""
    n = len(pixels)
    if n == 0:
        return b""
    bw = _BitWriter()
    # 首个像素在 rdp == 0 时不触发 REPEATED 状态
    bw.write(pixels[0], bpp)
    prev_v = pixels[0]
    i = 1
    while i < n:
        v = pixels[i]
        bw.write(v, bpp)
        i += 1
        if v == prev_v:
            rep = 0
            while i + rep < n and pixels[i + rep] == v:
                rep += 1
            take = min(rep, 73)
            if take <= 10:
                for _ in range(take):
                    bw.write(1, 1)
                i += take
                if i < n:
                    bw.write(0, 1)
                    nxt = pixels[i]
                    bw.write(nxt, bpp)
                    prev_v = nxt
                    i += 1
            else:
                for _ in range(11):
                    bw.write(1, 1)
                bw.write(take - 10, 6)
                i += take
                if i < n:
                    nxt = pixels[i]
                    bw.write(nxt, bpp)
                    prev_v = nxt
                    i += 1
        else:
            prev_v = v
    return bw.finish()


def rle_decode_lvgl_verify(data: bytes, total: int, bpp: int) -> list[int]:
    """严格逐行复刻 lv_font_fmt_txt.c 的 get_bits + rle_next 用于生成期 100% 比特级自检。"""
    padded = data + b"\x00\x00"
    mask_map = {1: 0x1, 2: 0x3, 3: 0x7, 4: 0xF, 6: 0x3F, 8: 0xFF}

    def get_bits(bit_pos: int, length: int) -> int:
        mask = mask_map[length]
        byte_pos = bit_pos >> 3
        bp = bit_pos & 7
        if bp + length >= 8:
            in16 = (padded[byte_pos] << 8) + padded[byte_pos + 1]
            return (in16 >> (16 - bp - length)) & mask
        return (padded[byte_pos] >> (8 - bp - length)) & mask

    state = 0  # 0=SINGLE, 1=REPEATED, 2=COUNTER
    rdp = 0
    prev_v = 0
    count = 0
    out: list[int] = []
    for _ in range(total):
        if state == 0:
            ret = get_bits(rdp, bpp)
            if rdp != 0 and prev_v == ret:
                count = 0
                state = 1
            prev_v = ret
            rdp += bpp
        elif state == 1:
            v = get_bits(rdp, 1)
            count += 1
            rdp += 1
            if v == 1:
                ret = prev_v
                if count == 11:
                    count = get_bits(rdp, 6)
                    rdp += 6
                    if count != 0:
                        state = 2
                    else:
                        ret = get_bits(rdp, bpp)
                        prev_v = ret
                        rdp += bpp
                        state = 0
            else:
                ret = get_bits(rdp, bpp)
                prev_v = ret
                rdp += bpp
                state = 0
        else:
            ret = prev_v
            count -= 1
            if count == 0:
                ret = get_bits(rdp, bpp)
                prev_v = ret
                rdp += bpp
                state = 0
        out.append(ret)
    return out


def pack_4bpp_plain(pixels: list[int]) -> bytes:
    """将 4-bpp 像素紧密打包（每字节高 4 位存前像素、低 4 位存后像素，stride=0）。"""
    out = bytearray((len(pixels) + 1) // 2)
    for idx, q in enumerate(pixels):
        if (idx & 1) == 0:
            out[idx >> 1] = (q & 0xF) << 4
        else:
            out[idx >> 1] |= q & 0xF
    return bytes(out)


def split_sparse_cmaps(cps: list[int], max_span: int = 0x7FFF) -> list[list[int]]:
    """将非 ASCII 码点按最大跨度 <= 0x7FFF 自动分块，彻底杜绝 uint16_t range_length 溢出。"""
    if not cps:
        return []
    chunks: list[list[int]] = []
    cur: list[int] = [cps[0]]
    for cp in cps[1:]:
        if cp - cur[0] > max_span:
            chunks.append(cur)
            cur = [cp]
        else:
            cur.append(cp)
    chunks.append(cur)
    return chunks


def load_font_with_style(
    path: Path,
    px_size: int,
    *,
    ttc_index: int = 0,
    weight_axis: int | None = None,
) -> ImageFont.FreeTypeFont:
    """加载 TrueType/OpenType/TTC 字体，并按字号自动匹配可变字体视觉尺寸与字重轴。"""
    ft = ImageFont.truetype(str(path), px_size, index=ttc_index)
    if weight_axis is not None:
        try:
            axes = ft.get_variation_axes()
            axis_vals = []
            for ax in axes:
                name = ax.get("name", b"")
                if name in (b"Weight", "Weight"):
                    val = max(ax.get("minimum", 100), min(ax.get("maximum", 900), weight_axis))
                    axis_vals.append(val)
                elif name in (b"Optical Size", "Optical Size"):
                    val = max(ax.get("minimum", 17), min(ax.get("maximum", 96), px_size))
                    axis_vals.append(val)
                else:
                    axis_vals.append(ax.get("default", 400))
            if axis_vals:
                ft.set_variation_by_axes(axis_vals)
        except Exception:
            pass
    return ft


def rasterize_font(
    cjk_font: ImageFont.FreeTypeFont,
    latin_font: ImageFont.FreeTypeFont | None,
    px_size: int,
    codepoints: list[int],
    symbol_name: str,
    *,
    bpp: int = 4,
    compressed: bool = True,
    fallback: str | None = None,
    tabular_digits: bool = False,
) -> tuple[str, int]:
    """将中英文混排或精简字符集光栅化为标准 LVGL 9 静态 C 字库代码块。"""
    if bpp not in (4, 8):
        raise ValueError(f"仅支持 4-bpp 或 8-bpp，收到: {bpp}")
    if compressed and bpp != 4:
        raise ValueError("当前压缩编码器仅针对 4-bpp 启用")

    ascent, descent = cjk_font.getmetrics()
    if latin_font is not None:
        la, ld = latin_font.getmetrics()
        ascent = max(ascent, la)
        descent = max(descent, ld)
    base_line = max(2, descent)
    line_height = ascent + descent

    # 等宽数字统计（供 40 px 时钟数字稳定居中不抖动）
    digit_max_adv = 0
    if tabular_digits:
        d_ft = latin_font if latin_font is not None else cjk_font
        for dch in "0123456789":
            digit_max_adv = max(digit_max_adv, int(round(float(d_ft.getlength(dch)))) + 1)

    bitmap_bytes = bytearray()
    glyph_dscs: list[tuple[int, int, int, int, int, int]] = [
        (0, 0, 0, 0, 0, 0),
    ]

    pad = px_size
    canvas_w = px_size * 3
    canvas_h = px_size * 3
    origin_x = pad
    origin_y = pad + ascent

    for cp in codepoints:
        ch = chr(cp)
        is_ascii = 0x20 <= cp <= 0x7E
        use_ft = latin_font if (latin_font is not None and is_ascii) else cjk_font
        adv_px = float(use_ft.getlength(ch))

        # 修复空格步进过窄，统一整数像素步进避免 16 px 浮点裂缝与中英粘连
        if cp == 0x20:
            adv_int = max(4, int(round(max(adv_px, px_size * 0.31))))
            glyph_dscs.append((len(bitmap_bytes), adv_int * 16, 0, 0, 0, 0))
            continue

        img = Image.new("L", (canvas_w, canvas_h), 0)
        draw = ImageDraw.Draw(img)
        draw.text((origin_x, origin_y), ch, fill=255, font=use_ft, anchor="ls")
        bbox = img.getbbox()
        if bbox is None:
            adv_int = max(1, int(round(adv_px)))
            glyph_dscs.append((len(bitmap_bytes), adv_int * 16, 0, 0, 0, 0))
            continue

        x0, y0, x1, y1 = bbox
        box_w = x1 - x0
        box_h = y1 - y0
        ofs_x = x0 - origin_x
        ofs_y = origin_y - y1

        adv_int = max(1, int(round(adv_px)))
        if tabular_digits and "0" <= ch <= "9":
            adv_int = max(digit_max_adv, box_w + 2)
            ofs_x = (adv_int - box_w) // 2
        else:
            # 防止负左侧偏移或墨迹超步进引发相邻字形相撞粘连
            if ofs_x < 0:
                ofs_x = 0
            min_safe_adv = ofs_x + box_w + 1
            if adv_int < min_safe_adv:
                adv_int = min_safe_adv

        crop = img.crop(bbox)
        raw8 = crop.tobytes()
        b_idx = len(bitmap_bytes)
        if bpp == 8:
            bitmap_bytes.extend(raw8)
        else:
            # 精确四舍五入映射至 LVGL opa4_table[k] = k * 17（最大灰度误差 <= 3%，零发暗发糊）
            q4 = [(b + 8) // 17 for b in raw8]
            if compressed:
                # 行间 XOR 预滤波（对应 LV_FONT_FMT_TXT_COMPRESSED）
                xored = q4[:box_w]
                for row_y in range(1, box_h):
                    cur_off = row_y * box_w
                    prev_off = cur_off - box_w
                    for col_x in range(box_w):
                        xored.append(q4[cur_off + col_x] ^ q4[prev_off + col_x])
                encoded = rle_encode_lvgl(xored, 4)
                # 强制逐字形 100% 比特级往返自检
                decoded = rle_decode_lvgl_verify(encoded, box_w * box_h, 4)
                if decoded != xored:
                    raise RuntimeError(f"RLE 压缩自检失败: {symbol_name} U+{cp:04X} ({ch})")
                bitmap_bytes.extend(encoded)
            else:
                bitmap_bytes.extend(pack_4bpp_plain(q4))
        glyph_dscs.append((b_idx, adv_int * 16, box_w, box_h, ofs_x, ofs_y))

    # 压缩字体数组末尾追加 2 字节 0x00 保护填充，杜绝 LVGL get_bits 跨字节预读越界
    if compressed:
        bitmap_bytes.extend(b"\x00\x00")

    # 严守 LV_FONT_FMT_TXT_LARGE == 0 时的 20-bit bitmap_index 上限（1 MiB）
    max_bidx = max(d[0] for d in glyph_dscs)
    if max_bidx >= (1 << 20):
        raise RuntimeError(
            f"{symbol_name} 最大 bitmap_index={max_bidx} 超出 20 位上限(1,048,575)！"
        )

    ascii_full = len(codepoints) >= 95 and all(codepoints[i] == 32 + i for i in range(95))
    non_ascii_cps = [cp for cp in codepoints if cp >= 0x7F]
    mode_tag = f"{bpp}-bpp RLE+XOR" if compressed else f"{bpp}-bpp"

    lines: list[str] = []
    lines.append(f"/* ---- {symbol_name}: {px_size}px {mode_tag} ({len(codepoints)} 字) ---- */")
    lines.append(f"static LV_ATTRIBUTE_LARGE_CONST const uint8_t {symbol_name}_bitmap[] = {{")
    for i in range(0, len(bitmap_bytes), 16):
        chunk = ", ".join(f"0x{b:02x}" for b in bitmap_bytes[i : i + 16])
        lines.append(f"    {chunk},")
    lines.append("};")
    lines.append("")

    lines.append(f"static const lv_font_fmt_txt_glyph_dsc_t {symbol_name}_glyph_dsc[] = {{")
    for idx, (bi, aw, bw, bh, ox, oy) in enumerate(glyph_dscs):
        comment = " /* reserved */" if idx == 0 else ""
        lines.append(
            f"    {{.bitmap_index = {bi}, .adv_w = {aw}, .box_w = {bw}, "
            f".box_h = {bh}, .ofs_x = {ox}, .ofs_y = {oy}}},{comment}"
        )
    lines.append("};")
    lines.append("")

    cmap_entries: list[str] = []
    if ascii_full and non_ascii_cps:
        cmap_entries.append(
            "    {\n"
            "        .range_start = 32, .range_length = 95, .glyph_id_start = 1,\n"
            "        .unicode_list = NULL, .glyph_id_ofs_list = NULL, .list_length = 0,\n"
            "        .type = LV_FONT_FMT_TXT_CMAP_FORMAT0_TINY,\n"
            "    },"
        )
        chunks = split_sparse_cmaps(non_ascii_cps)
        gid_cursor = 96
        for cidx, chunk_cps in enumerate(chunks, start=1):
            c_start = chunk_cps[0]
            c_end = chunk_cps[-1]
            u_arr = f"{symbol_name}_unicode_list_{cidx}"
            lines.append(f"static const uint16_t {u_arr}[] = {{")
            offsets = [cp - c_start for cp in chunk_cps]
            for i in range(0, len(offsets), 12):
                row_s = ", ".join(f"0x{o:04x}" for o in offsets[i : i + 12])
                lines.append(f"    {row_s},")
            lines.append("};")
            lines.append("")
            cmap_entries.append(
                "    {\n"
                f"        .range_start = {c_start}, .range_length = {c_end - c_start + 1}, "
                f".glyph_id_start = {gid_cursor},\n"
                f"        .unicode_list = {u_arr}, .glyph_id_ofs_list = NULL, "
                f".list_length = {len(chunk_cps)},\n"
                "        .type = LV_FONT_FMT_TXT_CMAP_SPARSE_TINY,\n"
                "    },"
            )
            gid_cursor += len(chunk_cps)
    else:
        chunks = split_sparse_cmaps(codepoints)
        gid_cursor = 1
        for cidx, chunk_cps in enumerate(chunks):
            c_start = chunk_cps[0]
            c_end = chunk_cps[-1]
            u_arr = f"{symbol_name}_unicode_list_{cidx}"
            lines.append(f"static const uint16_t {u_arr}[] = {{")
            offsets = [cp - c_start for cp in chunk_cps]
            for i in range(0, len(offsets), 12):
                row_s = ", ".join(f"0x{o:04x}" for o in offsets[i : i + 12])
                lines.append(f"    {row_s},")
            lines.append("};")
            lines.append("")
            cmap_entries.append(
                "    {\n"
                f"        .range_start = {c_start}, .range_length = {c_end - c_start + 1}, "
                f".glyph_id_start = {gid_cursor},\n"
                f"        .unicode_list = {u_arr}, .glyph_id_ofs_list = NULL, "
                f".list_length = {len(chunk_cps)},\n"
                "        .type = LV_FONT_FMT_TXT_CMAP_SPARSE_TINY,\n"
                "    },"
            )
            gid_cursor += len(chunk_cps)

    lines.append(f"static const lv_font_fmt_txt_cmap_t {symbol_name}_cmaps[] = {{")
    lines.extend(cmap_entries)
    lines.append("};")
    lines.append("")
    cmap_count = len(cmap_entries)

    bitmap_fmt = "LV_FONT_FMT_TXT_COMPRESSED" if compressed else "LV_FONT_FMT_TXT_PLAIN"
    stride_val = 1 if bpp == 8 else 0
    static_bm = 1 if (bpp == 8 and not compressed) else 0

    lines.append(f"static const lv_font_fmt_txt_dsc_t {symbol_name}_dsc = {{")
    lines.append(f"    .glyph_bitmap = {symbol_name}_bitmap,")
    lines.append(f"    .glyph_dsc = {symbol_name}_glyph_dsc,")
    lines.append(f"    .cmaps = {symbol_name}_cmaps,")
    lines.append("    .kern_dsc = NULL,")
    lines.append("    .kern_scale = 0,")
    lines.append(f"    .cmap_num = {cmap_count},")
    lines.append(f"    .bpp = {bpp},")
    lines.append("    .kern_classes = 0,")
    lines.append(f"    .bitmap_format = {bitmap_fmt},")
    lines.append(f"    .stride = {stride_val},")
    lines.append("};")
    lines.append("")

    lines.append(f"const lv_font_t {symbol_name} = {{")
    lines.append("    .get_glyph_dsc = lv_font_get_glyph_dsc_fmt_txt,")
    lines.append("    .get_glyph_bitmap = lv_font_get_bitmap_fmt_txt,")
    lines.append(f"    .line_height = {line_height},")
    lines.append(f"    .base_line = {base_line},")
    lines.append("    .subpx = LV_FONT_SUBPX_NONE,")
    lines.append(f"    .static_bitmap = {static_bm},")
    lines.append("    .underline_position = -2,")
    lines.append("    .underline_thickness = 1,")
    lines.append(f"    .dsc = &{symbol_name}_dsc,")
    if fallback is not None:
        lines.append(f"    .fallback = &{fallback},")
    lines.append("};")
    lines.append("")
    return "\n".join(lines), len(bitmap_bytes)


def resolve_default_latin_font(explicit: Path | None) -> Path | None:
    """解析平切方头几何无衬线拉丁字体路径。"""
    if explicit is not None and explicit.is_file():
        return explicit
    for cand in DEFAULT_LATIN_CANDIDATES:
        if cand.is_file():
            return cand
    return None


def resolve_default_cjk_font(explicit: Path | None) -> Path:
    """解析中文字体路径（优先显式参数，缺省自动探测系统 PingFang.ttc）。"""
    if explicit is not None:
        if explicit.is_file():
            return explicit
        raise FileNotFoundError(f"指定中文字体不存在: {explicit}")
    for cand in DEFAULT_CJK_CANDIDATES:
        if cand.is_file():
            return cand
    for hit in sorted(glob.glob("/System/Library/AssetsV2/**/PingFang*.ttc", recursive=True)):
        p = Path(hit)
        if p.is_file():
            return p
    raise FileNotFoundError("未找到可用的 PingFang 中文字体，请通过 --font 显式指定")


def main() -> None:
    parser = argparse.ArgumentParser(
        description=(
            "生成 BotBod Muse Charm 全量 GB2312 一级汉字 4-bpp 压缩 16/18/22/28 + 40px 时钟字库"
        )
    )
    parser.add_argument(
        "--font",
        type=Path,
        default=None,
        help="中文字体文件路径（支持 .ttc/.ttf/.otf，缺省自动探测系统 PingFang.ttc）",
    )
    parser.add_argument(
        "--latin-font",
        type=Path,
        default=None,
        help="可选平切几何无衬线拉丁字体路径（缺省自动选用系统 SFNS.ttf）",
    )
    parser.add_argument(
        "--idx-regular",
        type=int,
        default=3,
        help="中文字体常规字重 TTC 索引（PingFang SC Regular=3）",
    )
    parser.add_argument(
        "--idx-medium",
        type=int,
        default=7,
        help="中文字体中等字重 TTC 索引（PingFang SC Medium=7）",
    )
    parser.add_argument(
        "--idx-semibold",
        type=int,
        default=11,
        help="中文字体半粗字重 TTC 索引（PingFang SC Semibold=11）",
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=ESP32_DIR / "main" / "botbod_font_zh.c",
        help="输出 C 源码路径",
    )
    args = parser.parse_args()

    cjk_path = resolve_default_cjk_font(args.font)
    is_ttc = cjk_path.suffix.lower() == ".ttc"
    idx_reg = args.idx_regular if is_ttc else 0
    idx_med = args.idx_medium if is_ttc else 0
    idx_semi = args.idx_semibold if is_ttc else 0
    latin_path = resolve_default_latin_font(args.latin_font)

    cps = collect_charset()
    cps_28 = collect_title_28_charset()
    cps_clock = sorted(ord(c) for c in CLOCK_40_CHARS)

    # (symbol, px, charset, cjk_ttc_idx, latin_weight, bpp, compressed, fallback, tabular_digits)
    specs: list[tuple[str, int, list[int], int, int, int, bool, str | None, bool]] = [
        ("botbod_font_zh_16", 16, cps, idx_reg, 460, 4, True, None, False),
        ("botbod_font_zh_18", 18, cps, idx_med, 530, 4, True, None, False),
        ("botbod_font_zh_22", 22, cps, idx_semi, 610, 4, True, None, False),
        ("botbod_font_zh_28", 28, cps_28, idx_semi, 650, 4, True, "botbod_font_zh_22", False),
        ("botbod_font_clock_40", 40, cps_clock, idx_semi, 580, 8, False, None, True),
    ]

    blocks: list[str] = []
    sizes_info: list[str] = []
    total_b = 0
    for sym, px, charset, cjk_idx, latin_w, bpp, comp, fb, is_tab in specs:
        cjk_ft = load_font_with_style(cjk_path, px, ttc_index=cjk_idx)
        lat_ft = (
            load_font_with_style(latin_path, px, weight_axis=latin_w)
            if latin_path is not None
            else None
        )
        body, nbytes = rasterize_font(
            cjk_ft,
            lat_ft,
            px,
            charset,
            sym,
            bpp=bpp,
            compressed=comp,
            fallback=fb,
            tabular_digits=is_tab,
        )
        blocks.append(body)
        sizes_info.append(f"{px}px={nbytes} B")
        total_b += nbytes

    header = (
        "/*\n"
        " * Copyright (c) BotBod Contributors\n"
        " * 由 gen_ui_fonts.py 生成的 Muse Charm 风格 16/18/22/28 px "
        "(4-bpp RLE+XOR) + 40 px (8-bpp) 字库\n"
        " * - 16/18/22 px：全量 GB2312 一级汉字(3,755) + 现代高频字 + 源码汉字 + 完整中英文标点\n"
        " * - 28 px：大号精简主标题与滑动确认标题"
        "（配置 .fallback = &botbod_font_zh_22 兜底零缺字）\n"
        " * - 40 px：快捷面板大号等宽实时数字时钟（8-bpp 零拷贝静态位图）\n"
        " * SPDX-License-Identifier: Apache-2.0\n"
        " */\n\n"
        '#include "lvgl.h"\n\n'
        "#ifndef LV_ATTRIBUTE_LARGE_CONST\n"
        "#define LV_ATTRIBUTE_LARGE_CONST\n"
        "#endif\n\n"
    )
    args.out.write_text(header + "\n".join(blocks), encoding="utf-8")
    print(
        f"已生成 {args.out}: 16/18/22px 共 {len(cps)} 字 (非ASCII {len(cps) - 95}), "
        f"28px 精简标题 {len(cps_28)} 字 (fallback->22px), 40px 时钟 {len(cps_clock)} 字; "
        f"中文字体={cjk_path}; 拉丁字体={latin_path}; {', '.join(sizes_info)}, "
        f"位图总计 {total_b / 1024:.1f} KiB"
    )


if __name__ == "__main__":
    main()
