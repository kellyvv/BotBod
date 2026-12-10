# BotBod 物理主权、隐私边界与防篡改安全模型

## 一、四大物理主权不变式

BotBod 将用户的物理空间隐私与实体设备控制权置于任何云端自动化之上，全链路强制执行四条不可逾越的不变式：

1. **严禁云端静默远程开麦**：任何云端智能体均无权在用户不知情的情况下远程激活设备麦克风。音频采集仅由设备本地实体物理按键触发（如微雪 1.75C 按住 **PWR** 键、Zephyr 挂件长按实体键）或未来明确开启的本地离线唤醒门控触发；语音播报工具 `botbod_speak` 严禁附带开启麦克风。
2. **敏感操作必须触发实体新确认**：凡涉及资金转账、消息群发、外设控制或高风险系统指令，必须由云端发起 `botbod_ask_approval`，并在实体设备端弹出新的交互确认界面或物理按键提示。每条 `approval.request` 均颁发全局唯一 `approval_id`、一次性 `interaction_id`、高熵防重放 `nonce_token`（32 至 128 字符）与精确截止时间戳 `expires_at_ms`；终端本地实施单次落锤与按键双边沿清洗，严禁重放、多发或复用旧确认。
3. **默认禁止烧录不可逆硬件熔丝**：全部开发与日常烧录流程严禁默认熔断芯片物理安全熔丝，防止用户开发板永久锁死；仅在生产部署场景中由运维人员主动管理独立生成的安全启动签名密钥与加密策略。
4. **全链路凭据与隐私脱敏**：所有设备配网令牌（`bbsdk_`）、访问令牌（`bbdt_`）、刷新令牌（`bbrt_`）、Webhook 签名密钥、Wi-Fi 口令及长二进制媒体负载均禁止以明文形态写入串口日志、中枢运行日志或审计明细（设备端与网页烧录台统一输出长度加 SHA-256 前缀指纹）。

## 二、纯自主传输与身份加密体系

根据 [ADR-0005 全面自主化演进](../adr/ADR-0005-full-autonomy-strip-muse.md)，传输与鉴权体系完全收敛为开放标准与纯自主密码学原语，彻底移除历史旧协议及遗留密钥配置项：

1. **`BBP-Lite/1.0` 传输安全与自主令牌生命周期**：
   - 生产环境通过 TLS 加密 HTTPS/WSS 暴露配网端点与统一南向通道 `wss://<hub>/ws/bbp-lite/v1`，原生 ESP32 固件启用 `CONFIG_MBEDTLS_CERTIFICATE_BUNDLE=y` 与 `CONFIG_ESP_TLS_INSECURE=n` 校验服务端证书链；
   - `hub/src/botbod_hub/provisioning/service.py` 严格实现纯自主三前缀令牌体系（`bbsdk_` 配网引导令牌、`bbdt_` 短期访问令牌、`bbrt_` 刷新令牌）：
     - `POST /device_token/mint` 以常量时间比对校验引导凭据，签发绑定 `device_id` 的访问与刷新令牌对；
     - `POST /device_token/refresh` 仅接受纯自主 `bbrt_` 前缀并执行一次性原子轮转作废，重放旧刷新令牌立即拒收并记录审计事件；
     - WebSocket 建连强制同时校验 `Authorization: Bearer <bbdt_...>`、`X-BotBod-Device-Id` 与 `X-BBP-Version: 1.0`；
   - **严格同源重定向防护**：设备与客户端携带认证头调用配网或令牌端点时，严禁跟随跨主机 `301`/`302` 重定向，防止自主令牌意外泄露。
2. **`BBP-BLE/1.0` 双向设备证明与会话载荷密封**：
   - 面向超低功耗蓝牙挂件（`firmware/botbod-zephyr/`）与手机伴侣中继（`companion/`），定义两层零第三方依赖的空口安全机制（完整矢量见 `spec/test-vectors/vectors/bbp_ble_frames.json`）：
     - **双向身份证明（`bb-ble-auth-v1`）**：以 32 字节预共享主密钥结合盐值 `botbod-ble-auth-v1-salt` 与信息标签 `bb-ble-auth-v1`，经 RFC 5869 `HKDF-SHA256` 派生认证密钥，按 `HMAC-SHA256(auth_key, challenge_16b || device_id_utf8 || nonce_8b)` 计算 32 字节证明标签并执行恒定时间比对；未通过认证前挂件对外隐匿离线缓存段数且拒绝任何清理指令；
     - **会话载荷密封（`bb-ble-seal-v1`）**：纯标准库零第三方密码库实现，经 RFC 5869 `HKDF-SHA256` 将预共享主密钥与双端握手随机材料 `challenge_16b || device_nonce_8b || companion_nonce_8b || device_id_utf8` 派生为每次会话独立的 32 字节加密密钥 `enc_key` 与 32 字节认证密钥 `mac_key`（彻底根除跨会话 Nonce 复用风险），采用 `HMAC-SHA256-CTR + HMAC-SHA256-128` 先加密后认证，8 字节单调递增序列号与方向字节严格绑定关联认证数据（`device_id` + 4 字节空口帧头），防窃听、防篡改与防跨设备错序重放。
3. **北向双端鉴权与本机伴侣零外网隔离**：
   - 远端物理 MCP 服务启用 OAuth 2.1 Bearer 中间件并执行细粒度工具权限隔离（如 `botbod_read_sensors` 严格只读，不可越权触发写设备状态）；
   - 入站网络钩子强制启用 Standard Webhooks（HMAC-SHA256 签名 + 时间戳防重放时间窗）；
   - 可选本机伴侣插件 `adapters/local-companion/` 仅依赖 Python 标准库 `asyncio` 访问本机 Unix 域套接字（默认 `/run/botbod-companion/companion.sock`），零网络客户端依赖，并在加载阶段主动拦截任何外网 URL 协议或敏感凭据键名；
   - 中枢全局配置 `HubConfig`（`hub/src/botbod_hub/config.py`）对 `provisioning_hmac_secret`、`oauth_shared_secret`、`oauth_public_key` 等敏感配置实施脱敏掩码与统一 `RedactingLogFilter` 过滤。

## 三、中枢三层安全防御与故障闭锁

中枢 `hub/src/botbod_hub/security/` 对所有发往实体硬件的 MCP 调用与设备控制指令实施三层串联拦截：

1. **第一层：静态策略引擎（`security/policy.py`）**：
   - 拦截危险或未白名单指令；
   - 核验用户设置的免打扰时段与音量上限（约束 `botbod_speak` 与非紧急卡片推送）；
   - 对 `botbod_capture_snapshot` 强制核查本地相机拍照开关授权并要求触发硬件强制指示灯点亮。
2. **第二层：执行作用域校验（`security/policy.py`）**：
   - 核对当前工具调用是否严格限定在当次有效用户请求意图范围之内，防止智能体在普通问答中越权探测无关传感或重复触发控制命令；若调用缺少关联用户请求上下文，作用域状态显式标注为未评估而非伪造通过。
3. **第三层：物理审批门控（`security/approval.py`）与故障闭锁**：
   - 对高风险操作颁发具备严格超时期限（`ttl_seconds` 5 至 300 秒）与一次性 `nonce_token` 的审批请求；
   - 严格贯彻**故障闭锁默认拒绝**原则：一旦等待审批超时（`decided_at_ms > expires_at_ms` 或 `decision == "timeout"`）、`nonce_token` 重放/不匹配、终端离线断开、策略解析报错或审计账本落盘失败，系统一律返回拒绝执行，绝不在异常状态下放行任何物理动作。

## 四、防篡改哈希链审计账本

中枢安全组件 `AuditLedger`（`hub/src/botbod_hub/security/ledger.py`）同时维护 SQLite WAL 索引表与只追加 JSONL 审计账本文件：

- **链式摘要结构**：首条记录的 `prev_hash` 固定为 64 个 `'0'`；后续每条记录的 `entry_hash` 严格按 `sha256(prev_hash + canonical_json_without_hash)` 计算（采用键名排序与无额外空格的标准紧凑 JSON 序列化，对应确定性测试向量 `spec/test-vectors/vectors/audit_ledger_chain.json`）。
- **并发与进程锁保护**：同时使用线程互斥锁与操作系统级文件锁，确保高并发多智能体调用下链指针严格线性单调递增而不产生分叉。
- **敏感载荷脱敏**：账本中对令牌、密钥、认证头字段自动掩码替换，对图片、音频等二进制载荷仅记录字节长度与 SHA-256 摘要。
- **独立离线验真**：支持通过 `hub/src/botbod_hub/audit_cli.py` 对账本执行逐行重算哈希并核对双态存储一致性，任何中间篡改或删行操作均会被立即定位识破。

## 五、固件安全扫描、无隐私诊断与合规门控

1. **嵌入式 C 静态安全扫描与内存防越界验证**：
   - `firmware/botbod-zephyr/scripts/check_firmware_safety.py` 在主机侧与持续集成中自动拦截敏感变量日志泄露、危险十六进制转储、非全词白名单串口命令匹配与降级编译警告标志；
   - `firmware/botbod-esp32/tests/`、`firmware/botbod-zephyr/tests/` 与 `firmware/bbp-lite-4g/tests/` 均在主机侧启用 AddressSanitizer / UndefinedBehaviorSanitizer 执行 C99 边界与跨语言向量测试，确保零堆分配协议核无内存越界与泄漏风险。
2. **无隐私结构化错误上报（`device.error`）**：
   - 设备发生崩溃或外设异常后，经 `BBP-Lite/1.0` 扩展原语 `device.error` 上报的诊断信息仅包含分类（`crash` / `audio` / `display` / `network` / `security` / `storage` / `internal`）、错误码、脱敏摘要（上限 1024 字符）、重启计数与固件版本，严禁夹带任何用户语音、对话文本或网络凭据。
3. **全仓零豁免五项合规与签名私钥双指纹门控**：
   - `scripts/check_compliance.py` 对全仓全部受管目录执行零例外扫描，持续拦截非开源形象指纹、第三方品牌唤醒词、公开开发测试私钥（文件与公钥 DER 双 SHA-256 穿透检测）、GPL 视频编码标识符、专有令牌与域名及符号链接穿透。
