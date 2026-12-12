# 多语言架构与 5 分钟新增语种贡献指南

> 语言：**简体中文** | [English](en/i18n-architecture.md)

BotBod 从架构层原生面向全球开源社区，覆盖**网页前端、自托管中枢、ESP32 原生固件与开源文档**四端多语言体系，并由纯标准库门控工具 [scripts/check_i18n.py](../../scripts/check_i18n.py) 在本地与持续集成中强制保障零缺译、零占位符错配与零断链。

---

## 一、四端多语言架构一览

| 层级 | 文件位置 | 语言标识与基准 | 占位符格式 |
|---|---|---|---|
| **网页控制台、刷机台、角色画廊与 React 主控制台** | `web/i18n-core.js`、`web/i18n.js`、`web/console-i18n.js`、`web/avatars-i18n.js`、`console-ui/src/`（产出 `console-dist/`） | `en`（国际默认）、`zh-CN`、`ja` | `{name}` 命名占位符 |
| **自托管中枢后端** | `hub/src/botbod_hub/locales/*.json`（由 `i18n.py` 启动时动态发现，支持 `BOTBOD_DEFAULT_LANG`） | 以 `en.json` 为基准键集合，未知语种自动回落 `en` | `{name}` 与格式说明符 |
| **ESP32 原生嵌入式固件** | `firmware/botbod-esp32/main/botbod_i18n.h` 与 `botbod_i18n.c` | `BB_STR_*` 枚举与 `k_lang_meta` 注册表动态解析 | C 格式化说明符（`%s`、`%d`、`%02u` 等） |
| **开源文档体系** | `README.md`、`README.zh-CN.md`、`docs/guides/`、`docs/guides/en/` | 英文主首页 + 简体中文互切导航 | Markdown 站内相对链接 |

---

## 二、5 分钟为 BotBod 新增第三/第四种语言（以法语 `fr` 为例）

### 第 1 步：扩展网页端与 React 主控制台词典（约 2 分钟）

1. 在共享归一化内核 `web/i18n-core.js` 中：
   - 将 `"fr"` 追加至 `SUPPORTED_LANGS`；
   - 在 `tryNormalizeLang()` 中添加该语种的主语言前缀归一化规则（例如 `if (prefix === "fr") return "fr";`）；
   - `detectInitialLang()`、`persistLang()` 与 `syncLangToUrl()` 会自动对全部静态页与 React 主控制台生效（切语时自动同步 URL `?lang=`，避免刷新回弹）；
2. 打开 `web/i18n.js`、`web/console-i18n.js` 与 `web/avatars-i18n.js`：
   - 复制 `STRINGS` 中的 `en` 冻结对象区块，新增 `"fr": Object.freeze({ ... })`，并完整翻译全部键；
3. 在对应页面语言选择器（`web/index.html`、`web/avatars.html`、`web/console.html` 以及 `console-ui/src/components/AppShell.tsx` / `AuthView.tsx`）中添加 `"fr"` 选项，并运行 `cd console-ui && npm run typecheck && npm run build` 刷新 `console-dist/`；
4. **安全与格式约定**：
   - 所有词条必须与 `en` 保持 **100% 键集合一致**，不得漏键或多键；
   - 严禁删改或重命名 `{version}`、`{count}`、`{error}` 等花括号占位符与格式说明符；
   - 所有文案均以纯文本写入 DOM，严禁嵌入原生 HTML 标签；`console-ui/src/` 内严禁面向用户的硬编码中文。

### 第 2 步：新增中枢后端语言包（约 1 分钟）

中枢 `hub/src/botbod_hub/i18n.py` 会在加载时**自动扫描** `hub/src/botbod_hub/locales/*.json`（零硬编码语言白名单）：

1. 将 `hub/src/botbod_hub/locales/en.json` 复制为 `hub/src/botbod_hub/locales/fr.json`；
2. 逐条翻译键值，保持 JSON 键名、列表长度、逐项 `{placeholder}` 与格式说明符与 `en.json` 完全一致，且无空串值；
3. 无需修改 `i18n.py` 即可通过 `Accept-Language`、`X-BotBod-Lang`、`?lang=fr` 或容器变量 `BOTBOD_DEFAULT_LANG=fr` 自动识别。

### 第 3 步：扩展 ESP32 原生固件本地化表（约 1 分钟）

如果仓库已启用 `firmware/botbod-esp32/main/botbod_i18n.h` 与 `botbod_i18n.c`：

1. 在 `botbod_i18n.h` 的 `botbod_lang_t` 中追加新语言枚举值（例如 `BOTBOD_LANG_FR`），并确认所有 `BB_STR_*` 枚举项完整；
2. 在 `botbod_i18n.c` 中同步更新 `k_lang_meta` 元数据表与 `k_i18n_table` 对应语言列（`botbod_i18n_parse_code()` 与 `botbod_i18n_match_accept_language()` 会自动遍历 `k_lang_meta`，无需手写二元分支），并在 `botbod_prov_core.c` 串口 `>lang=` 归一化逻辑中同步放行新语种短码，同时确保：
   - 每个 `BB_STR_*` 枚举项都有对应的非空翻译；
   - C 风格格式化占位符（如 `%s`、`%d`、`%u`、`%02u`）的数量、标志、宽度、精度、类型与出现顺序与英文基准表**完全一致**（否则嵌入式运行时调用 `snprintf` 会造成内存越界风险）；
   - 如新增非 ASCII 字符集（如重音符号、假名、谚文等），请重新运行 `firmware/botbod-esp32/scripts/gen_ui_fonts.py`（脚本已自动扫描 `botbod_i18n.c`）确保 LVGL 字库覆盖所需码点范围。

### 第 4 步：可选补充文档翻译与语言互切栏（约 1 分钟）

1. 如贡献新语言文档，请仿照 `README.zh-CN.md` 与 `docs/guides/en/` 的结构在文档顶部添加互切导航栏；
2. 确认所有站内相对链接指向真实存在的文件路径，无断链。

---

## 三、运行全栈多语言门控与持续集成验证

提交代码或发起 Pull Request 前，在仓库根目录执行全栈门控脚本：

```bash
# 人类可读详细报告（严格全栈模式，CI 默认执行）
.venv/bin/python scripts/check_i18n.py --root . --strict-full --verbose

# 机器可读 JSON 输出（供 CI 流水线解析）
.venv/bin/python scripts/check_i18n.py --root . --strict-full --format json

# 运行门控脚本自身单元测试与代码风格检查
.venv/bin/pytest -q scripts/tests/test_check_i18n.py
.venv/bin/ruff check scripts/check_i18n.py scripts/tests/test_check_i18n.py
```

### 常见门控错误码与排查方式

| 规则编号 | 触发原因 | 修复方式 |
|---|---|---|
| `AUDIT-EMPTY` / `AUDIT-MISSING` | 扫描目录为空或缺失关键端词典目录（故障闭锁） | 恢复缺失的语言包、词典或指南文件 |
| `WEB-KEYS` | `web/*i18n.js` 某语言缺少键或存在多余键 | 对照基准语言补全或移除多余键名 |
| `WEB-EMPTY` | 网页词条值为空串（非受控白名单键） | 补充完整译文，切勿留空 |
| `WEB-PLACEHOLDER` | 跨语言 `{placeholder}` 或格式说明符集合不一致 | 核对参数名及格式说明符，确保各语言完全一致 |
| `WEB-EN-CJK` | `en` 词条中意外混入中文汉字 | 替换为纯正英文表达 |
| `HUB-KEYS` / `HUB-EMPTY` / `HUB-LIST-LEN` / `HUB-PLACEHOLDER` / `HUB-EN-CJK` | `hub/src/botbod_hub/locales/*.json` 相对 `en.json` 出现缺键、空串、列表长度不齐、逐项占位符/格式说明符错配或英文混入汉字 | 按报错键名与列表索引同步修正对应 JSON 文件 |
| `FW-KEYS` / `FW-EMPTY` / `FW-PLACEHOLDER` / `FW-EN-CJK` | 固件 `botbod_i18n.h` / `botbod_i18n.c` 缺失枚举译文、值为空、`printf` 占位符标志/宽度/精度/顺序不匹配或英文表含汉字 | 对照 `BB_STR_*` 枚举补全并严格对齐 `%s`/`%d`/`%02u` 格式符 |
| `DOCS-LINK` / `DOCS-CROSSLINK` / `DOCS-EN-CJK` | `README.md` 与 `README.zh-CN.md` 缺少互链、文档内断链或英文文档正文混入中文汉字 | 修正相对路径或将英文文档残留中文翻译为地道英文 |
| `CONSOLE-UI-CJK` / `CONSOLE-DIST-SYNC` | `console-ui/src/` 存在面向用户的硬编码中文，或 `console-dist/` 缺失/过期未同步 | 迁移文案至 `web/console-i18n.js` 并重新运行 `cd console-ui && npm run build` |

返回码约定：`0` 表示全部通过，`1` 表示检测到多语言违规，`2` 表示参数错误或执行异常（故障闭锁）。
