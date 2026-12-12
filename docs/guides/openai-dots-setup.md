# 新手 3 分钟极速上手与 OpenAI Dots 永久直连教程

> 语言：**简体中文** | [English](en/openai-dots-setup.md)

这份教程面向第一次接触 BotBod 的普通用户，提供两条从零到「按硬件侧键说话 → 圆屏角色按语境做表情并丝滑开口回复」的完整路径：

| 路线 | 适合谁 | 是否需要公网隧道 | 配置耗时 | 核心能力 |
|---|---|---|---|---|
| **路线一：Gemini 免隧道直连（`gemini-direct`）** | 刚拿到硬件，想最快开口聊天的新手 | **不需要**（纯局域网） | 约 3 分钟 | 1 把 API Key 包办语音识别、对话与语音合成，开机秒回 |
| **路线二：OpenAI Dots 永久直连（`openai-dots-mcp`）** | 希望硬件接入 ChatGPT / OpenAI Dots 生态、帮你查邮件日程和执行自动化任务 | **需要 1 条固定 HTTPS 域名**（免费永久方案见下文） | 约 5 分钟（配 1 次终身免折腾） | 原生 MCP 2.0 + OAuth 2.1，支持实时语音事件唤醒、硬件审批与情绪动作联动 |

> **提示**：两条路线可以同时启用并共存。按一下微雪 1.75C 右侧**下方按键**，即可在 `gemini-direct` 与 `openai-dots-mcp` 之间随时切换。

---

## 准备工作（两条路线共用）

1. **启动本机中枢**（在项目根目录执行）：
   ```bash
   ./deploy/quickstart.sh
   ```
2. **完成首次初始化**：
   - 浏览器打开本机控制台 `http://127.0.0.1:8080/`；
   - 设置一个 **6 位以上的本机中枢管理员口令**（**请务必记住它**，后面给 OpenAI Dots 做 OAuth 授权时要用）；
   - 按页面提示配置好语音识别与语音播报（推荐直接选 **Google Gemini** 预设，填 1 把 `GEMINI_API_KEY` 即可同时启用 `gemini-transcribe-1` 听写与 `gemini-3.8-flash-tts` 播报）。
3. **确认硬件已连线**：
   - 确认微雪 1.75C 已连接家庭 Wi-Fi 与本机中枢（可在控制台设备栏看到设备在线，如 `bb-175c-xxxxxx`）。
   - 如果还未刷机或配网，请先看 [硬件板卡与烧录指南](board-flashing.md)。

---

## 路线一：1 把 Key 免隧道 3 分钟上手（`gemini-direct`）

无需公网域名、无需配置隧道、无需外网穿透，最适合首次开箱体验。

### 第 1 步：启用 `gemini-direct`

1. 打开本机控制台 `http://127.0.0.1:8080/` → 进入 **「我的 Bot」**；
2. 点击 **「+ 新增接入 Bot」**（或直接编辑已有卡片），选择 **「Google Gemini 原生直连（免隧道一钥全通）」**（`gemini-direct`）；
3. **API Key** 留空即可自动复用你在语音设置里填过的 Gemini 密钥（也可单独填写），模型保持默认 **`gemini-3.5-flash-lite`**；
4. 勾选 **启用** 并点击 **设为默认主力** 保存。

### 第 2 步：按微雪侧键开始对话

1. **按一下微雪右侧上方电源/语音键**：右上角出现弧形声波，开始聆听；
2. 对着微雪说一句话，例如：
   - 打招呼：「你好呀，今天过得怎么样？」
   - 夸奖互动：「你今天这套衣服真可爱！」
   - 日常问答：「给我讲一个简短的冷笑话。」
3. **再按一下同一按键结束说话**：中枢自动听写 → Gemini 流式思考 → 按语境自动推断情绪并下发 `avatar.cue` → 丝滑流式播报到微雪扬声器，角色会先做出起手表情再跟着你的声音起伏自然讲话。

---

## 路线二：3 步永久直连 OpenAI Dots（MCP 2.0 + OAuth 2.1）

### 避坑必读：为什么一定要用「永久固定域名」？

很多人在这一步觉得麻烦，**90% 的折腾都来自使用临时隧道**：
- 临时免费隧道（如 Pinggy 免费版 60 分钟强制过期、`trycloudflare.com` 偶尔限流且重启必换随机网址）一旦换域名，**ChatGPT 插件又不支持原地修改服务器地址**，就只能把「删旧插件 → 新建插件 → 重新授权 → 重新建语音监听规则」整套重做一遍。
- 只要改用下面的 **永久免费固定域名**，你只需要按本节操作 **1 次**；之后重启电脑、重启中枢、甚至断电一周再开机，本地已加密持久化的 OAuth 令牌与 MCP 2.0 事件订阅都会**自动恢复**，无需再次配置。

---

### 第 1 步：给本机 8080 端口配一条永久固定 HTTPS 域名（二选一）

#### 推荐方案 A：Tailscale Funnel（零买域名、免费永久、1 行命令，最适合普通用户）

1. 前往 [Tailscale 官网](https://tailscale.com/download) 安装并登录你的账号（macOS / Windows / Linux 均支持，个人版免费）；
2. 在 Tailscale 网页后台 **DNS** 页面开启 **MagicDNS** 与 **HTTPS Certificates**（按页面提示点两下即可）；
3. 在本机终端执行这一行命令，让公网 HTTPS 永久指向本机 `8080` 端口且后台常驻：
   ```bash
   tailscale funnel --bg 8080
   ```
4. 终端会给出你专属的永久固定地址，形如：
   ```text
   https://你的机器名.你的尾网名.ts.net
   ```

#### 推荐方案 B：Cloudflare 免费命名隧道（如果你已有自己的域名）

1. 在 Cloudflare Zero Trust 后台创建一个命名隧道（Named Tunnel），把公网主机名（例如 `botbod.你的域名.com`）指向 `http://127.0.0.1:8080`，复制隧道令牌（Tunnel Token）；
2. 打开 BotBod 本机控制台 `http://127.0.0.1:8080/` → **网络与隧道** → 选择 **固定域名隧道（`named_tunnel`）**，填入公网根地址与隧道令牌保存；中枢以后启动会自动拉起隧道，无需另开终端。

#### 临时体验备选（不推荐长期使用，60 分钟过期）

如果只想先花 5 分钟试用效果，可在终端执行：
```bash
ssh -o ServerAliveInterval=30 -p 443 -R0:127.0.0.1:8080 a.pinggy.io
```
> 注意：免费版终端窗口不能关闭，且 60 分钟后会过期换域名。

#### 核实隧道与中枢就绪

拿到你的固定公网地址 `https://<你的固定域名>` 后，在终端执行下面命令做一次外网检查：
```bash
curl -fsS https://<你的固定域名>/healthz
```
只要看到返回 `"status":"ok"` 与 `"mcp_mounted":true`，再回到 BotBod 控制台确认：
- **「我的 Bot」** 中已启用 **「OpenAI Dots (MCP 2.0)」**（`openai-dots-mcp`）并设为默认主力；
- 如在控制台配置了公网根地址，也顺手填上 `https://<你的固定域名>`。

---

### 第 2 步：在 ChatGPT 添加「BotBod 物理硬件」并完成 OAuth 授权

请严格按以下点击路径操作：

1. 在浏览器打开 `https://chatgpt.com` 并登录你的账号；
2. 点击左下角头像 → **设置** → **集成** → **插件**；
3. 点击右上角 **添加** → 选择 **添加自定义 MCP 服务器**；
4. 按下表填写弹窗字段：

   | 字段 | 填写内容 |
   |---|---|
   | **名称** | `BotBod 物理硬件` |
   | **描述** | `连接本地 BotBod 中枢与微雪圆屏硬件，支持语音对话、情绪播报与事件监听` |
   | **连接方式** | 选择 **`服务器 URL`** |
   | **服务器地址** | `https://<你的固定域名>/mcp`（注意末尾必须带 `/mcp`） |
   | **身份验证** | 选择 **`OAuth`**（无需手填 Bearer 令牌） |

5. 勾选底部的风险提示确认框（**我已了解，并希望继续**），点击 **创建为插件**；
6. 点击 **继续连接到 BotBod 物理硬件**，浏览器会自动跳转到你的本机授权确认页（`https://<你的固定域名>/oauth/authorize`）：
   - 确认 **「绑定智能体身份」** 下拉框选中了 **`OpenAI Dots (MCP 2.0) (openai-dots-mcp)`**；
   - 输入你在准备工作里设置的 **本机中枢管理员口令**；
   - 点击 **确认授权**，等待 2 秒自动跳回 ChatGPT。
7. 回到 **「BotBod 物理硬件」** 插件详情页，确认状态为 **已连接**，且能力清单显示已加载 **6 个工具** 与 **5 个事件**（包含 `hardware.voice_message`）。

---

### 第 3 步：在 Dots 对话中粘贴 1 句激活话术

1. 打开 ChatGPT / Dots 对话页面；
2. 点击输入框左下角 **「+」** 菜单，勾选启用刚刚建好的 **「BotBod 物理硬件」** 插件；
3. 直接复制下面整段话术发送给 Dots：

```text
请帮我完成「BotBod 物理硬件」的语音监听初始化：
1. 调用 botbod_list_devices 确认我的微雪硬件在线；
2. 创建一个实时事件触发规则（名称为「微雪语音与圆屏回复」），监听「BotBod 物理硬件」的 hardware.voice_message 事件；
3. 以后每当收到 hardware.voice_message 事件时：
   - 读取 data.text（我按硬件侧键说的话）和 data.node_id；
   - 结合你的工具（邮件、日历、记忆等）处理后，立即调用 botbod_speak 用 1~3 句简洁自然的中文口语播报回复，并根据回复语境主动传入 emotion（neutral/happy/excited/curious/thinking/shy/surprised/alert/comfort）与 gesture（none/wave/celebrate/curious/pet/startle/ponder）让角色做出贴合语境的表情动作；
   - 如果有清单、多条邮件摘要或长内容，再顺手调用 botbod_show_card 推送到圆屏；
   - 涉及发邮件、改日程、外部写操作等高风险动作时，先调用 botbod_ask_approval 等我在实体按键确认；
4. 现在先调用 botbod_speak（带 emotion="excited", gesture="celebrate"）在微雪上跟我说一句「太棒啦，Dots 已经永久连上你的微雪啦」。
```

4. 等几秒钟，你会同时看到：
   - Dots 回复「新语音规则已启用」，右上角 **活动** 面板里出现状态为 **监控中** 的「微雪语音与圆屏回复」规则；
   - 你的微雪圆屏角色做出欢呼起手动作，并丝滑清晰地播报出欢迎语！

至此全部配置完毕！以后直接按一下微雪侧键说话、再按一下提交，Dots 就会自动处理并开口回复。

---

## 附：角色语境情绪与动作对照表

无论使用 `gemini-direct` 还是 `openai-dots-mcp`，中枢都会把情绪与手势转换为 `avatar.cue` 发往微雪（即使 AI 未显式传参，中枢也会根据回复文本毫秒级自动推断）：

| 语境场景 | `emotion` | 默认 `gesture` | 播报节奏 | 16 剪辑完整包动作 | 8 剪辑变装包（如法式默剧装）降级动作 |
|---|---|---|---|---|---|
| 日常客观播报（报时、查邮件摘要） | `neutral` | `none` | 从容（`calm`） | 从容随声起伏 + 句间眨眼停顿 | 从容随声起伏 + 句间眨眼停顿 |
| 问候、开心、好消息 | `happy` | `wave` | 常规/活泼 | 招手问候（`clip 7`） | 亲昵微笑反应（`clip 11`） |
| 重大好消息、庆祝、搞定任务 | `excited` | `celebrate` | 活泼（`lively`） | 欢呼庆祝（`clip 5`） | 欢呼庆祝（`clip 5`） |
| 反问、疑问、新奇发现 | `curious` | `curious` | 常规（`normal`） | 歪头好奇（`clip 8`） | 抬头专注聆听（`clip 1`） |
| 分析、梳理步骤、深度建议 | `thinking` | `ponder` | 从容（`calm`） | 托腮思索（`clip 15`） | 专注思索（`clip 2`） |
| 被夸奖、感谢、亲密互动 | `shy` | `pet` | 从容（`calm`） | 羞涩撒娇（`clip 11`） | 羞涩撒娇（`clip 11`） |
| 道歉、安慰、关怀鼓励 | `comfort` | `pet` | 从容（`calm`） | 温柔撒娇（`clip 11`） | 温柔撒娇（`clip 11`） |
| 意外惊喜、紧急提醒、告警 | `surprised` / `alert` | `startle` | 常规（`normal`） | 惊觉专注（`clip 12`） | 警觉抬头（`clip 1`） |

---

## 常见问题与故障速查

### 1. 按微雪说话后，圆屏弹出「OpenAI Dots 暂未连线」

说明硬件语音已经成功传到中枢并识别完毕，但当前没有活跃的 Dots 监听订阅。按下面顺序 30 秒查清：
1. **查外网隧道是否存活**：在终端执行 `curl -fsS https://<你的固定域名>/healthz`，如果返回 `502` 或超时，重启你的 Tailscale Funnel / 隧道进程；
2. **查订阅是否落盘**：检查本机文件 `data/secrets/mcp_event_subscriptions.json` 是否存在（不存在说明 Dots 还没完成第 3 步事件订阅）；
3. **查 Dots 自动化规则状态**：打开 ChatGPT → **定时任务 / 活动**，确认「微雪语音与圆屏回复」状态为 **监控中** 且绑定的是当前已连接的「BotBod 物理硬件」插件。

### 2. 之前用临时隧道过期换了新域名，怎么切到新地址？

因为 ChatGPT 不支持原地编辑已有自定义 MCP 插件的服务器 URL，请按以下顺序操作避免重名或旧规则抢答：
1. 在 ChatGPT **设置 → 集成 → 插件** 中，删除指向失效旧域名的「BotBod 物理硬件」；
2. 用新固定域名按第 2 步重新创建「BotBod 物理硬件」并完成 OAuth 授权；
3. 在 Dots **定时任务** 中暂停旧规则，再发送第 3 步激活话术生成新规则。

### 3. 忘记了本机中枢管理员口令怎么办？

管理员口令仅以单向哈希保存于 `data/console/state.json`，系统不存储明文。可在你本机终端运行下面命令交互式重设（输入时不回显）：

```bash
cd /path/to/BotBuddy && .venv/bin/python -c '
import getpass, json
from pathlib import Path
from botbod_hub.console.auth import hash_admin_password
p1 = getpass.getpass("输入新管理员口令（至少6位）: ")
p2 = getpass.getpass("再次确认新口令: ")
assert len(p1) >= 6 and p1 == p2, "两次输入不一致或长度不足6位"
fp = Path("data/console/state.json")
d = json.loads(fp.read_text("utf-8"))
d["admin_password_hash"] = hash_admin_password(p1)
fp.write_text(json.dumps(d, ensure_ascii=False, indent=2) + "\n", "utf-8")
print("管理员口令已更新！请重启中枢进程使新口令生效。")
'
```
> 改完务必重启本机中枢进程（重新运行 `./deploy/quickstart.sh` 或重启 uvicorn），新口令才会加载进内存生效。

### 4. 重启电脑或中枢后，需要重新给 Dots 授权吗？

**不需要。** 只要你的公网固定域名不变，中枢会自动从加密存储恢复 OAuth 客户端/令牌（`data/secrets/mcp_oauth_state.json`）与活跃事件订阅（`data/secrets/mcp_event_subscriptions.json`），重启后直接按微雪说话即可继续使用。

### 5. 想临时切回免隧道直连聊天怎么办？

按一下微雪右侧**下方按键**，圆屏顶部会循环切换当前活跃智能体（`openai-dots-mcp` ↔ `gemini-direct`），切到 `gemini-direct` 即可无需隧道直接对话。
