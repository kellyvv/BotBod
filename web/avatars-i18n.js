// BotBod 60 FPS 角色画廊三语国际化与内置角色元数据回退模块（简体中文、英文、日文）
// 共用 i18n-core.js 的标准语言码、跨页共享存储键 botbod.ui.lang 与纯文本 DOM 渲染器。

import {
  DEFAULT_LEGACY_LANG_KEYS,
  SUPPORTED_LANGS,
  UI_LANG_STORAGE_KEY,
  applyDocumentTranslations,
  createTranslator,
  detectInitialLang,
  normalizeLang,
  persistLang,
  syncLangToUrl,
  tryNormalizeLang,
} from "./i18n-core.js";

const CJK_RE = /[\u4e00-\u9fff]/;

export const STRINGS = Object.freeze({
  "zh-CN": Object.freeze({
    pageTitle: "BotBod 60 FPS 角色画廊 · 一键热刷换装",
    brandTitle: "BotBod 60 FPS 角色画廊",
    brandSub: "微雪 ESP32-S3-Touch-AMOLED-1.75C 圆屏媒体流一键热刷",
    navLabel: "主导航",
    navFlasher: "完整固件刷机台",
    navConsole: "统一控制台",
    langLabel: "界面语言",
    noscript: "本角色画廊需要启用 JavaScript，请开启后使用桌面端 Chrome 或 Edge 浏览器访问。",
    heroKicker: "466×466 AMOLED · 原生 60 FPS · BC1 块级差分流",
    heroTitle: "点一下，免重编为你的 BotBod 热刷全新 60 FPS 灵魂",
    heroDesc:
      "全部角色均已通过纯黑居中归一化、分层柔体骨骼与三段式无缝衔接渲染、MMU 零拷贝热点前置及固件同源 C11 全帧零误差校验。支持直接通过浏览器 Web Serial 仅热刷 0xC20000 媒体分区。",
    controlBarLabel: "筛选与烧录模式",
    filterAll: "全部角色",
    filterClassic7: "经典七重奏",
    filterBotbod: "BotBod 原创",
    searchLabel: "搜索角色",
    searchPlaceholder: "搜索角色名或标签…",
    modeToggleLabel: "烧录模式",
    modeMedia: "极速热刷形象（推荐）",
    modeFull: "首次完整安装（固件+形象）",
    hintMedia:
      "极速热刷模式：仅向 0xC20000 媒体分区写入所选 .bbdv 文件（微雪 1.75C 在 921600 波特率下实测约 35~100 秒，依角色包体大小而定；浏览器若以较低波特率握手耗时会更长），绝不擦除已烧录固件、Wi-Fi 与 NVS 配对配置。",
    hintFull:
      "首次完整安装模式：按五分片真实偏移烧录引导、分区表、OTA、固件与所选角色媒体包，严格跳过 NVS [0x11000, 0x1D000) 保护区间。",
    gridLabel: "60 FPS 角色列表",
    btnPreview: "7 态预览",
    btnFlashMedia: "热刷此角色",
    btnFlashFull: "完整烧录此角色",
    btnChecking: "安全校验中…",
    btnBlocked: "清单校验未通过",
    stagePreviewLabel: "查看 7 态三段式预览：",
    unsupported: "请使用桌面端 Chrome 或 Edge（支持 Web Serial）",
    notAllowed: "Web Serial 需在 https 或 localhost 安全上下文运行",
    verifiedBadge: "C11 全帧 0 误差",
    mmuLabel: "MMU 零拷贝",
    framesUnit: "帧",
    estPrefix: "热刷约 ",
    estSuffix: " 秒",
    fullEstPrefix: "完整安装约 ",
    fullEstSuffix: " 秒",
    fullEstFwPrefix: "含 ",
    fullEstFwSuffix: " MiB 固件",
    fullEstFallback: "含完整固件五分片",
    emptySearch: "没有匹配该筛选条件的角色，请清空关键词重试。",
    loadFailed: "无法加载角色目录，请确认通过本地或静态 HTTP 服务访问（勿用 file:// 直接打开）：",
    manifestBlocked: "清单安全校验已拦截以下角色（对应按钮已锁定禁用）：",
    manifestInvalidFallback: "清单校验失败",
    listSeparator: "；",
    flashErasing: "正在擦除闪存，请勿拔出 USB 线…",
    flashConnected: "已连接开发板，正在烧录：",
    flashDone: "烧录完成！若板卡未自动重启，请轻按复位或重插 USB，开机即享 60 FPS 新形象。",
    modalDialogLabel: "角色详情与 7 态动作预览",
    modalClose: "关闭预览",
    modalSheetTitle: "7 态三段式 60 FPS 实拍连拍（起势 / 循环 / 收势）",
    modalSheetAlt: "{name} 7 态动作预览图",
    metricSize: "媒体流体积",
    metricPeak: "单帧峰值",
    metricMmu: "MMU 热点命中",
    metricVerify: "C11 逐帧核验",
    metricOffset: "目标分区偏移",
    metricSha: "SHA-256 校验",
    cliSectionLabel: "命令行快速热刷",
    cliHeading: "也支持使用标准 esptool 命令行通过 USB 极速写入（绝不覆盖 NVS 配对区）：",
    footerNote:
      "提示：请先关闭其他占用串口的终端工具再点击热刷；所有清单均须先通过 NVS 区间 [0x11000, 0x1D000) 预检门控后方可解锁烧录。",
    "series.classic7": "经典七重奏",
    "series.botbod": "BotBod 原创",
  }),

  en: Object.freeze({
    pageTitle: "BotBod 60 FPS Avatar Gallery · Instant Hot-Flash",
    brandTitle: "BotBod 60 FPS Avatar Gallery",
    brandSub: "One-click BBDV01 hot-flash for Waveshare ESP32-S3-Touch-AMOLED-1.75C",
    navLabel: "Primary navigation",
    navFlasher: "Full Web Flasher",
    navConsole: "BotBod Console",
    langLabel: "Language",
    noscript: "This avatar gallery requires JavaScript. Enable JavaScript and use Chrome or Edge on a desktop computer.",
    heroKicker: "466×466 AMOLED · Native 60 FPS · BC1 Block Delta Stream",
    heroTitle: "One-click 60 FPS avatar hot-swap for your BotBod",
    heroDesc:
      "Every character is normalized on a pitch-black AMOLED canvas, rendered with 3-stage seamless loops, MMU hot-intro placement, and bit-exact C11 host decoder verification. Hot-flash only the 0xC20000 media partition straight from Chrome or Edge.",
    controlBarLabel: "Filters and flash mode",
    filterAll: "All Avatars",
    filterClassic7: "Classic 7 Set",
    filterBotbod: "BotBod Originals",
    searchLabel: "Search avatars",
    searchPlaceholder: "Search avatar or tag…",
    modeToggleLabel: "Flash mode",
    modeMedia: "Hot-Flash Avatar Only",
    modeFull: "Full Install (FW + Avatar)",
    hintMedia:
      "Hot-flash mode writes only the selected .bbdv stream to 0xC20000 (~35–100 s measured at 921600 baud depending on pack size; lower browser baud rates take longer). Existing firmware, Wi-Fi and NVS pairing stay untouched.",
    hintFull:
      "Full install mode writes all 5 partition-offset images (bootloader, partition table, OTA, app, and avatar) while strictly protecting NVS [0x11000, 0x1D000).",
    gridLabel: "60 FPS avatar list",
    btnPreview: "7-State Sheet",
    btnFlashMedia: "Hot-Flash Avatar",
    btnFlashFull: "Install Full Pack",
    btnChecking: "Verifying…",
    btnBlocked: "Manifest Blocked",
    stagePreviewLabel: "Inspect 7-state preview for ",
    unsupported: "Use desktop Chrome or Edge for Web Serial",
    notAllowed: "Web Serial requires https or localhost",
    verifiedBadge: "C11 0-Error Verified",
    mmuLabel: "MMU Zero-Copy",
    framesUnit: "frames",
    estPrefix: "~",
    estSuffix: "s hot-flash",
    fullEstPrefix: "~",
    fullEstSuffix: "s full",
    fullEstFwPrefix: "incl. ",
    fullEstFwSuffix: " MiB FW",
    fullEstFallback: "full 5-part install",
    emptySearch: "No avatars match your filter.",
    loadFailed: "Could not load avatar catalog. Serve web/ over http://localhost instead of file:// — ",
    manifestBlocked: "Manifest safety check blocked flashing for: ",
    manifestInvalidFallback: "invalid manifest",
    listSeparator: "; ",
    flashErasing: "Erasing flash, keep USB connected…",
    flashConnected: "Connected to board, flashing: ",
    flashDone: "Flash finished! Reboot or replug USB if needed to enjoy your new 60 FPS avatar.",
    modalDialogLabel: "Avatar details and 7-state preview",
    modalClose: "Close",
    modalSheetTitle: "7-State Three-Stage 60 FPS Contact Sheet (Intro / Loop / Outro)",
    modalSheetAlt: "{name} 7-state preview sheet",
    metricSize: "Stream Size",
    metricPeak: "Peak Frame",
    metricMmu: "MMU Hot Frames",
    metricVerify: "C11 Verification",
    metricOffset: "Partition Offset",
    metricSha: "SHA-256",
    cliSectionLabel: "Terminal hot-flash",
    cliHeading: "Prefer terminal flashing over USB? Write directly with standard esptool (NVS-safe):",
    footerNote:
      "Close any serial monitor before clicking flash. Every manifest must pass strict NVS [0x11000, 0x1D000) pre-validation before its flash button unlocks.",
    "series.classic7": "Classic 7 Set",
    "series.botbod": "BotBod Originals",
  }),

  ja: Object.freeze({
    pageTitle: "BotBod 60 FPS アバターギャラリー · ワンクリック熱書換",
    brandTitle: "BotBod 60 FPS アバターギャラリー",
    brandSub: "Waveshare ESP32-S3-Touch-AMOLED-1.75C 円形画面メディアストリーム即時書換",
    navLabel: "メインナビゲーション",
    navFlasher: "完全版 Web フラッシャー",
    navConsole: "統合コンソール",
    langLabel: "表示言語",
    noscript: "このアバターギャラリーには JavaScript が必要です。JavaScript を有効にし、PC の Chrome または Edge でアクセスしてください。",
    heroKicker: "466×466 AMOLED · ネイティブ 60 FPS · BC1 ブロック差分ストリーム",
    heroTitle: "ワンクリックで BotBod に 60 FPS の新キャラクターを即時着せ替え",
    heroDesc:
      "すべてのキャラクターは漆黒 AMOLED 中央正規化、3 段階シームレスループ、MMU ホットイントロ配置、C11 デコーダー全フレーム零誤差検証を通過済みです。Chrome / Edge から 0xC20000 メディア領域だけを直接書き換えられます。",
    controlBarLabel: "フィルターと書き込みモード",
    filterAll: "すべてのアバター",
    filterClassic7: "クラシック 7",
    filterBotbod: "BotBod オリジナル",
    searchLabel: "アバターを検索",
    searchPlaceholder: "キャラクター名やタグで検索…",
    modeToggleLabel: "書き込みモード",
    modeMedia: "アバターのみ高速書換（推奨）",
    modeFull: "初回フル導入（FW + アバター）",
    hintMedia:
      "高速書換モード：選択した .bbdv を 0xC20000 メディア領域のみへ書き込みます（921600 ボー実測 約 35〜100 秒、サイズとブラウザー交渉速度により変動）。既存ファームウェア・Wi-Fi・NVS 認証情報は消去されません。",
    hintFull:
      "初回フル導入モード：ブートローダー・パーティション表・OTA・ファームウェア・アバターの 5 分割イメージを正確なオフセットで書き込み、NVS [0x11000, 0x1D000) を厳格保護します。",
    gridLabel: "60 FPS アバター一覧",
    btnPreview: "7 状態プレビュー",
    btnFlashMedia: "このアバターを書換",
    btnFlashFull: "フルパックを書込",
    btnChecking: "安全性チェック中…",
    btnBlocked: "マニフェスト検証NG",
    stagePreviewLabel: "7 状態プレビューを表示：",
    unsupported: "Web Serial 対応の PC 版 Chrome または Edge をご利用ください",
    notAllowed: "Web Serial には https または localhost が必要です",
    verifiedBadge: "C11 全フレーム 0 誤差",
    mmuLabel: "MMU ゼロコピー",
    framesUnit: "フレーム",
    estPrefix: "書換 約 ",
    estSuffix: " 秒",
    fullEstPrefix: "フル導入 約 ",
    fullEstSuffix: " 秒",
    fullEstFwPrefix: "FW ",
    fullEstFwSuffix: " MiB 含む",
    fullEstFallback: "5 分割フル導入",
    emptySearch: "条件に一致するアバターが見つかりません。検索語をクリアしてお試しください。",
    loadFailed: "アバターカタログを読み込めません。file:// ではなく http://localhost 経由で開いてください：",
    manifestBlocked: "安全検証により以下のアバターの書き込みをブロックしました：",
    manifestInvalidFallback: "マニフェスト検証エラー",
    listSeparator: "；",
    flashErasing: "フラッシュを消去しています。USB ケーブルを抜かないでください…",
    flashConnected: "ボードに接続しました。書き込み中：",
    flashDone: "書き込み完了！自動で再起動しない場合はリセットまたは USB 再接続で 60 FPS 新アバターを楽しめます。",
    modalDialogLabel: "アバター詳細と 7 状態プレビュー",
    modalClose: "閉じる",
    modalSheetTitle: "7 状態・3 段階 60 FPS コンタクトシート（導入 / ループ / 収束）",
    modalSheetAlt: "{name} 7 状態プレビューシート",
    metricSize: "ストリーム容量",
    metricPeak: "最大フレーム",
    metricMmu: "MMU ホットヒット",
    metricVerify: "C11 フレーム検証",
    metricOffset: "対象オフセット",
    metricSha: "SHA-256 検証",
    cliSectionLabel: "コマンドライン書き込み",
    cliHeading: "USB 経由で標準 esptool コマンドから直接書き込むことも可能です（NVS 保護）：",
    footerNote:
      "注意：書き込む前に他のシリアルモニターを閉じてください。全マニフェストは NVS 保護区間 [0x11000, 0x1D000) の事前検証を通過した場合のみ書き込みが有効になります。",
    "series.classic7": "クラシック 7",
    "series.botbod": "BotBod オリジナル",
  }),
});

// 内置 10 套 60 FPS 角色的三语元信息映射（为 catalog.json 补充地道日文及缺失英文/中文回退）
export const AVATAR_LOCALE_META = Object.freeze({
  "jelly-blob": Object.freeze({
    "zh-CN": Object.freeze({
      name: "果冻怪",
      tagline: "满载气泡的冰蓝透明果冻体，柔体小手轻摆与全套变装道具丝滑衔接。",
      tags: Object.freeze(["晶透水感", "Q弹小手", "道具变装"]),
    }),
    en: Object.freeze({
      name: "Jelly",
      tagline: "Sparkling icy-blue translucent jelly blob with bouncy side arms and 60 FPS dynamic props.",
      tags: Object.freeze(["Translucent", "Bouncy Arms", "Dynamic Props"]),
    }),
    ja: Object.freeze({
      name: "ジェリー",
      tagline: "気泡がきらめくアイスブルーの半透明ゼリー。ぷるんと揺れる小さな手と着せ替え小道具が滑らかに連動します。",
      tags: Object.freeze(["半透明", "ぷるぷる両手", "小道具演出"]),
    }),
  }),
  "fox-plush": Object.freeze({
    "zh-CN": Object.freeze({
      name: "小狐狸",
      tagline: "暖橘白针织毛绒小狐狸，双尖耳独立柔体大甩摆，弯月笑眼治愈满满。",
      tags: Object.freeze(["暖橘毛绒", "柔体双耳", "道具变装"]),
    }),
    en: Object.freeze({
      name: "Fox",
      tagline: "Warm ginger plush fox with independent flexible ears, lively blink and party hat celebration.",
      tags: Object.freeze(["Plush Fur", "Flex Ears", "Dynamic Props"]),
    }),
    ja: Object.freeze({
      name: "フォックス",
      tagline: "温かみのあるオレンジ色のぬいぐるみキツネ。左右独立で揺れる大きな耳と笑顔が癒やしを届けます。",
      tags: Object.freeze(["ぬいぐるみ", "揺れる耳", "小道具演出"]),
    }),
  }),
  "blackcat-vinyl": Object.freeze({
    "zh-CN": Object.freeze({
      name: "小黑猫",
      tagline: "银紫轮廓光哑光黑猫手办，大黄眼斜睨敲电脑，欢呼时反差大笑。",
      tags: Object.freeze(["哑光潮玩", "柔体猫耳", "傲娇反差"]),
    }),
    en: Object.freeze({
      name: "Black Cat",
      tagline: "Matte-vinyl black cat with expressive yellow eyes, independent cat ears and stoic-to-joyful charm.",
      tags: Object.freeze(["Matte Vinyl", "Flex Ears", "Stoic Cute"]),
    }),
    ja: Object.freeze({
      name: "クロネコ",
      tagline: "銀紫のリムライトが映えるマット仕上げの黒猫フィギュア。クールな瞳から喜ぶ笑顔へのギャップが魅力です。",
      tags: Object.freeze(["マットトイ", "揺れる猫耳", "ツンデレ"]),
    }),
  }),
  "mech-robot": Object.freeze({
    "zh-CN": Object.freeze({
      name: "小机器人",
      tagline: "军绿战损重甲小机器人，独眼机械快门眨眼，说话时胸甲亮起青色声波均衡条。",
      tags: Object.freeze(["复古机甲", "光学快门", "声波均衡"]),
    }),
    en: Object.freeze({
      name: "Robot",
      tagline: "Weathered olive mecha with mechanical optic shutter blink and glowing chest audio equalizer.",
      tags: Object.freeze(["Retro Mecha", "Optic Shutter", "Audio EQ"]),
    }),
    ja: Object.freeze({
      name: "ロボット",
      tagline: "ウェザリング塗装のレトロ重装甲メカ。単眼の機械シャッター瞬きと胸部のシアン音声イコライザーが光ります。",
      tags: Object.freeze(["レトロメカ", "光学シャッター", "音声EQ"]),
    }),
  }),
  "astro-buddy": Object.freeze({
    "zh-CN": Object.freeze({
      name: "宇航员",
      tagline: "珠光白太空服配暖金透明面罩，发光豆豆眼与太空通讯耳麦星际值守。",
      tags: Object.freeze(["星际科幻", "琥珀面罩", "道具变装"]),
    }),
    en: Object.freeze({
      name: "Astronaut",
      tagline: "Glossy white astronaut with glowing eyes inside an amber visor and space comms gear.",
      tags: Object.freeze(["Sci-Fi", "Amber Visor", "Dynamic Props"]),
    }),
    ja: Object.freeze({
      name: "アストロ",
      tagline: "パールホワイトの宇宙服とアンバーバイザーの宇宙飛行士。光る瞳と通信ヘッドセットでデスクを見守ります。",
      tags: Object.freeze(["SF宇宙", "アンバーバイザー", "小道具演出"]),
    }),
  }),
  "crystal-prism": Object.freeze({
    "zh-CN": Object.freeze({
      name: "水晶人",
      tagline: "多面体璀璨棱镜晶体小人，纯黑圆屏上绽放梦幻七彩虹光与灵动晶臂。",
      tags: Object.freeze(["钻石棱镜", "虹彩折射", "道具变装"]),
    }),
    en: Object.freeze({
      name: "Crystal",
      tagline: "Multi-faceted rainbow crystal figurine sparkling vividly against pitch-black AMOLED.",
      tags: Object.freeze(["Diamond Prism", "Iridescent", "Dynamic Props"]),
    }),
    ja: Object.freeze({
      name: "クリスタル",
      tagline: "多面体プリズムの結晶キャラクター。漆黒 AMOLED の上で七色の屈折光と結晶アームが鮮やかに輝きます。",
      tags: Object.freeze(["プリズム結晶", "虹色屈折", "小道具演出"]),
    }),
  }),
  "sage-philosopher": Object.freeze({
    "zh-CN": Object.freeze({
      name: "哲学家",
      tagline: "月桂冠卷须古希腊哲学家，一手执卷一手戴大耳机写代码，自带奇妙反差萌。",
      tags: Object.freeze(["古希腊雕塑", "书卷画笔", "反差变装"]),
    }),
    en: Object.freeze({
      name: "Philosopher",
      tagline: "Laurel-crowned classical philosopher switching smoothly from parchment scroll to headphones and laptop.",
      tags: Object.freeze(["Sculpted Clay", "Scroll & Stylus", "Dynamic Props"]),
    }),
    ja: Object.freeze({
      name: "フィロソファー",
      tagline: "月桂冠を戴く古典哲学者。巻物から大型ヘッドホン＆ノートPCスタイルへ軽やかに切り替わります。",
      tags: Object.freeze(["古典彫刻", "巻物とペン", "ギャップ演出"]),
    }),
  }),
  "mochi-plush": Object.freeze({
    "zh-CN": Object.freeze({
      name: "软云豆",
      tagline: "奶杏色羊羔毛软萌小团子，率先搭载全套五大弹性进出场任务道具。",
      tags: Object.freeze(["BotBod 原创", "羊羔毛绒", "道具变装"]),
    }),
    en: Object.freeze({
      name: "Mochi",
      tagline: "Cream lambswool BotBod original featuring the full five-prop elastic choreography.",
      tags: Object.freeze(["BotBod Original", "Lambswool", "Dynamic Props"]),
    }),
    ja: Object.freeze({
      name: "モチ",
      tagline: "クリーム色ラムズウールの BotBod オリジナルマスコット。5 種の弾力アクション小道具をフル搭載しています。",
      tags: Object.freeze(["BotBodオリジナル", "ラムズウール", "小道具演出"]),
    }),
  }),
  "lumi-axolotl": Object.freeze({
    "zh-CN": Object.freeze({
      name: "星腮小绒",
      tagline: "手捧冰青星露水滴的治愈系六角恐龙，六簇发光星羽腮宛如海葵轻呼吸绽放。",
      tags: Object.freeze(["BotBod 原创", "六簇星羽", "水光星露"]),
    }),
    en: Object.freeze({
      name: "Lumi",
      tagline: "Healing axolotl companion cradling a glowing star droplet with six feathery animated gills.",
      tags: Object.freeze(["BotBod Original", "Star Gills", "Aqua Glow"]),
    }),
    ja: Object.freeze({
      name: "ルミ",
      tagline: "星しずくを抱く癒やし系ウーパールーパー。6 本の発光する羽鰓が呼吸に合わせてやさしく揺らぎます。",
      tags: Object.freeze(["BotBodオリジナル", "星羽えら", "アクア発光"]),
    }),
  }),
  "starling-fluff": Object.freeze({
    "zh-CN": Object.freeze({
      name: "毛绒小棕",
      tagline: "BotBod 60 FPS 电影级柔体骨骼管线开山之作，经典垂耳切高翘耳零重影典范。",
      tags: Object.freeze(["BotBod 原创", "大甩垂耳", "旗舰母版"]),
    }),
    en: Object.freeze({
      name: "Starling",
      tagline: "The flagship BotBod plush companion that pioneered the 60 FPS soft-body BBDV01 pipeline.",
      tags: Object.freeze(["BotBod Original", "Floppy Ears", "Flagship"]),
    }),
    ja: Object.freeze({
      name: "スターリング",
      tagline: "60 FPS ソフトボディ BBDV01 パイプラインを切り開いた BotBod フラッグシップの垂れ耳ぬいぐるみ相棒です。",
      tags: Object.freeze(["BotBodオリジナル", "垂れ耳", "フラッグシップ"]),
    }),
  }),
});

export const LANGUAGES = SUPPORTED_LANGS;
export const STORAGE_KEY = UI_LANG_STORAGE_KEY;
export const LEGACY_STORAGE_KEYS = DEFAULT_LEGACY_LANG_KEYS;

let current = "en";

export const language = () => current;
export const hasString = (key) => Object.hasOwn(STRINGS.en, key);

const translator = createTranslator(STRINGS, "en", {
  getLang: () => current,
});

export function ta(key, params = {}) {
  return translator(key, params);
}

export const t = ta;

export function pickText(lang, key, params = {}) {
  return translator.translate(lang, key, params);
}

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

export function translateGallery(doc) {
  applyDocumentTranslations(doc, ta, {
    prefix: "i18n",
    lang: current,
    titleKey: "pageTitle",
    langButtonAttr: "data-gallery-lang",
    langSelectAttr: "data-lang-select",
  });
}

function titleizePackId(packId) {
  const raw = String(packId || "Avatar").trim();
  if (!raw) return "Avatar";
  return raw
    .split(/[-_]+/)
    .filter(Boolean)
    .map((part) => part.charAt(0).toUpperCase() + part.slice(1))
    .join(" ");
}

function pickCleanEnglish(value) {
  if (typeof value !== "string") return "";
  const trimmed = value.trim();
  return trimmed && !CJK_RE.test(trimmed) ? trimmed : "";
}

// 为任意角色条目解析当前语言下的名称、副标题、简介与标签；
// 保证在英文模式下即使外部数据缺少 name_en 或仅含中文，也绝不泄露中文字符。
export function getAvatarLocaleMeta(avatar, lang = current) {
  const targetLang = normalizeLang(lang, "en");
  const packId = String(avatar?.pack_id || "");
  const builtin = Object.hasOwn(AVATAR_LOCALE_META, packId) ? AVATAR_LOCALE_META[packId] : null;
  const fallbackIdTitle = titleizePackId(packId);
  const enName = pickCleanEnglish(avatar?.name_en) || builtin?.en?.name || fallbackIdTitle;

  const seriesKey = avatar?.series ? `series.${String(avatar.series).toLowerCase()}` : "";
  const seriesLabel = seriesKey && hasString(seriesKey) ? pickText(targetLang, seriesKey) : "";

  if (targetLang === "en") {
    const tagline = pickCleanEnglish(avatar?.tagline_en) || builtin?.en?.tagline || "";
    const rawTags = Array.isArray(avatar?.tags_en)
      ? avatar.tags_en.map((item) => pickCleanEnglish(item)).filter(Boolean)
      : [];
    const tags = rawTags.length > 0 ? rawTags : (builtin?.en?.tags ? [...builtin.en.tags] : []);
    return {
      name: enName,
      subname: seriesLabel || packId,
      tagline,
      tags,
    };
  }

  if (targetLang === "ja") {
    const name = (typeof avatar?.name_ja === "string" && avatar.name_ja.trim())
      || builtin?.ja?.name
      || enName;
    const tagline = (typeof avatar?.tagline_ja === "string" && avatar.tagline_ja.trim())
      || builtin?.ja?.tagline
      || pickCleanEnglish(avatar?.tagline_en)
      || "";
    const tags = Array.isArray(avatar?.tags_ja) && avatar.tags_ja.length > 0
      ? avatar.tags_ja
      : builtin?.ja?.tags
        ? [...builtin.ja.tags]
        : Array.isArray(avatar?.tags_en)
          ? avatar.tags_en
          : [];
    return {
      name,
      subname: enName && enName !== name ? enName : seriesLabel,
      tagline,
      tags,
    };
  }

  // zh-CN
  const name = (typeof avatar?.name_zh === "string" && avatar.name_zh.trim())
    || builtin?.["zh-CN"]?.name
    || enName;
  const tagline = (typeof avatar?.tagline_zh === "string" && avatar.tagline_zh.trim())
    || builtin?.["zh-CN"]?.tagline
    || (typeof avatar?.tagline_en === "string" ? avatar.tagline_en : "");
  const tags = Array.isArray(avatar?.tags_zh) && avatar.tags_zh.length > 0
    ? avatar.tags_zh
    : builtin?.["zh-CN"]?.tags
      ? [...builtin["zh-CN"].tags]
      : Array.isArray(avatar?.tags_en)
        ? avatar.tags_en
        : [];
  return {
    name,
    subname: enName && enName !== name ? enName : seriesLabel,
    tagline,
    tags,
  };
}
