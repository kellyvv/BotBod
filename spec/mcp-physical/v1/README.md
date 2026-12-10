# MCP-Physical/1.0 远端物理工具契约规范（v1）

**MCP-Physical/1.0** 定义了 BotBod 中枢向云端个人智能体暴露的远端物理 MCP 服务契约。该服务基于 **Streamable HTTP** 传输层与 **OAuth 2.1 Bearer 鉴权中间件**运行，并强制执行四大物理主权不变式与三层安全防御。

---

## 一、传输层与 OAuth 2.1 鉴权作用域

- **传输端点**：`https://<hub-host>/mcp`（Streamable HTTP 协议）。
- **鉴权头**：`Authorization: Bearer <oauth2_access_token>`（支持标准 JWT 或不透明令牌自省）。
- **最小权限作用域映射**：
  - `physical:read`：允许调用 `botbod_list_devices` 与 `botbod_read_sensors`。
  - `physical:speak`：允许调用 `botbod_speak`。
  - `physical:ui`：允许调用 `botbod_show_card`。
  - `physical:approve`：允许调用 `botbod_ask_approval`。
  - `physical:camera`：允许调用 `botbod_capture_snapshot`。

---

## 二、四大物理安全硬约束

1. **严禁顺带远程开麦**：
   - `botbod_speak` 的入参及协议层禁止出现任何 `open_mic`、`listen_after` 或等效字段（`additionalProperties: false` 严格拦截）。
   - 麦克风采集仅能由硬件物理按键或本地离线唤醒触发。
2. **DND 免打扰与频控限流**：
   - 终端处于免打扰时段时，非 `critical` 紧急度的 `botbod_speak` 请求一律被策略引擎拦截并返回 `DND_ACTIVE`。
   - `botbod_show_card` 受正文截断与刷新频率门控约束，超频返回 `RATE_LIMITED`。
3. **拍摄强制亮指示灯与授权核验**：
   - `botbod_capture_snapshot` 必须校验设备本地相机授权开关及 `require_fresh_confirm` 策略。
   - 任何合法返回结果中 `led_indicator_lit` 字段必须为常量 `true`，代表物理拍摄指示灯已点亮。
4. **物理审批与故障闭锁默认拒绝**：
   - `botbod_ask_approval` 每次发起必须生成全新的 `approval_id`、`interaction_id` 与防重放 `nonce_token`。
   - 一旦发生审批超时、设备离线、策略检查异常或哈希链审计账本落盘失败，必须触发故障闭锁返回 `approved: false` 与 `fail_closed: true`（或返回标准故障闭锁错误体）。
5. **脱敏与审计全留痕**：
   - `botbod_list_devices` 严禁输出内网 IP、Wi-Fi SSID 或设备认证令牌；
   - `botbod_read_sensors` 仅允许读取设备 `device.guide` 自描述声明的只读传感器列表，越界查询返回 `SENSOR_UNSUPPORTED`；
   - 所有物理动作均同步写入防篡改哈希链审计账本并返回 `audit_entry_hash`；其中所有命令的参数摘要均对通用敏感 `data_b64` 字段执行与上游 `file.write` 一致的脱敏摘要（仅落盘 `data_len` 与 `data_sha256`，严禁明文留存 Base64 载体或 Bearer/键值对凭据）。

---

## 三、六大远端物理工具一览

完整工具定义见 `tools.json`（可直接由官方 `mcp==2.3.0` 的 `mcp.types.Tool.model_validate` 解析校验），独立入出参 Schema 位于 `schemas/` 目录：

| 工具名 | 所需作用域 | 只读/破坏性提示 | 核心安全字段 |
|---|---|---|---|
| `botbod_list_devices` | `physical:read` | 只读、幂等 | 脱敏设备清单，严禁内网坐标与凭据 |
| `botbod_speak` | `physical:speak` | 非只读、非破坏 | 严禁 `open_mic`；DND 检查；返回 `audit_entry_hash` |
| `botbod_show_card` | `physical:ui` | 非只读、非破坏 | 长度限幅与频控限流；返回 `audit_entry_hash` |
| `botbod_ask_approval` | `physical:approve` | 非只读、破坏性操作门控 | 强制 `fail_closed` 与 `audit_entry_hash` |
| `botbod_capture_snapshot` | `physical:camera` | 只读、非幂等 | 强制 `led_indicator_lit: true`、`image_sha256`、`audit_entry_hash` |
| `botbod_read_sensors` | `physical:read` | 只读、幂等 | 严格白名单只读；返回 `audit_entry_hash` |
