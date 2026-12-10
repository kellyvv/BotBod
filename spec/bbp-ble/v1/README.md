# BBP-BLE/1.0 超低功耗蓝牙挂件与伴侣空口规范（v1）

**BBP-BLE/1.0** 是 BotBod 完全自主设计的超低功耗蓝牙物理挂件（`firmware/botbod-zephyr/`）与手机伴侣中继核（`companion/`）之间的空口与会话封装协议。上行经手机伴侣中继统一转换为标准 `BBP-Lite/1.0` WebSocket 帧直连 BotBod 自托管中枢，不依赖任何第三方私有蓝牙协议。

---

## 一、自主 GATT 服务与特征 UUID

广播设备名前缀统一为 `"BotBod-"`，使用以下 BotBod 自主 128 位 UUID：

| 用途 | UUID | 属性 |
|---|---|---|
| **主服务（BotBod BLE Service）** | `bb010001-426f-7442-6f64-000000000001` | Primary Service |
| **控制通道特征（Control）** | `bb010002-426f-7442-6f64-000000000001` | Write Without Response + Notify |
| **数据与音频流特征（Data）** | `bb010003-426f-7442-6f64-000000000001` | Write Without Response + Notify |
| **串口诊断/配网特征（Console）** | `bb010004-426f-7442-6f64-000000000001` | Write + Notify |

---

## 二、紧凑二进制帧格式（4 字节定长头）

为适配超低功耗 MCU 零堆分配解析，所有控制与数据特征载荷均以 **4 字节定长网络字节序帧头** 起始，Python 打包格式为 `struct.pack(">2sBB", b"BB", version_type, flags)`：

| 字节偏移 | 长度 | 字段名 | 说明 |
|---|---|---|---|
| `0..1` | 2 B | `magic` | 固定魔数 `0x42 0x42`（ASCII `"BB"`） |
| `2` | 1 B | `version_type` | 高 4 位为协议主版本 `0x1`；低 4 位为帧类型码（`0x1..0xA`） |
| `3` | 1 B | `flags` | `bit0=end_of_stream`、`bit1=encrypted`、`bit2=offline_replay`、`bit3..7` 保留置零 |
| `4..N` | 可变 | `payload` | 帧载荷（单包上限 `244` 字节适配 BLE ATT MTU 247；超长载荷走有序分片） |

### 帧类型枚举（低 4 位）

| 类型码 | 名称 | 方向 | 说明 |
|---|---|---|---|
| `0x1` | `ping` | 双向 | 心跳与电量/状态探活 |
| `0x2` | `status` | 挂件 → 伴侣 | 返回电池电量、固件版本、离线缓存段数、当前模式与错误码 |
| `0x3` | `auth_challenge` | 伴侣 → 挂件 | 下发 16 字节随机挑战与时间戳 |
| `0x4` | `auth_proof` | 挂件 → 伴侣 | 回传基于 `bb-ble-auth-v1` 的 32 字节 HKDF-HMAC 身份证明 |
| `0x5` | `gesture` | 挂件 → 伴侣 | 物理按键与手势事件（单按、双按、长按、释放、审批允许、审批拒绝、切 Bot） |
| `0x6` | `approval_prompt` | 伴侣 → 挂件 | 下发待审批摘要提示与一次性 `approval_id` |
| `0x7` | `audio_chunk` | 挂件 → 伴侣 | 2 字节大端序号 + LC3/Opus 音频分片（`flags.bit0=1` 标记音频流结束） |
| `0x8` | `queue_ack` | 伴侣 → 挂件 | 伴侣确认已原子落盘/中继成功，挂件方可安全清理对应离线录音段 |
| `0x9` | `bot_switch` | 双向 | 切换或回显当前激活的云端智能体标识 |
| `0xA` | `error` | 双向 | 结构化错误码回执 |

---

## 三、双向身份认证与会话封装

1. **双向设备证明（`bb-ble-auth-v1`）**：
   - 使用预置或串口配网写入的 32 字节共享会话主密钥 `psk`，结合盐值 `b"botbod-ble-auth-v1-salt"` 与信息标签 `b"bb-ble-auth-v1"`，经 `HKDF-SHA256` 派生 32 字节认证密钥 `auth_key`；
   - 证明标签为 `HMAC-SHA256(auth_key, challenge_16b || device_id_utf8 || nonce_8b)`；双端均须使用恒定时间比对（`hmac.compare_digest`）。
2. **会话载荷密封（`bb-ble-seal-v1`，零三方依赖 Encrypt-then-MAC）**：
   - 每次双向认证握手成功后，强制混入本轮双端随机握手材料（16 字节 `challenge`、8 字节 `device_nonce`、8 字节 `companion_nonce` 与 `device_id`）派生独立会话密钥对，彻底杜绝跨会话密钥与随机数复用：
     - `info = b"bb-ble-seal-v1:" || challenge_16b || device_nonce_8b || companion_nonce_8b || device_id_utf8`
     - `key_material(64B) = HKDF-SHA256(salt=b"botbod-ble-seal-v1-salt", ikm=psk, info=info, length=64)`
     - `enc_key = key_material[0:32]`，`mac_key = key_material[32:64]`
   - 12 字节随机数向量固定为 `iv = direction_4b (uint32 BE) || seq_u64_be (uint64 BE)`（双向使用不同 `direction` 且帧序号单调递增）；
   - 关联认证数据 `aad = device_id_utf8 || b":" || header_4b`；
   - 流加密密钥流按块生成：`ks_block(i) = HMAC-SHA256(enc_key, b"bb-ble-seal-stream-v1:" || iv || i_u32_be)`，`ciphertext = plaintext XOR ks[:len(plaintext)]`；
   - 16 字节认证标签采用 Encrypt-then-MAC：`tag = HMAC-SHA256(mac_key, b"bb-ble-seal-tag-v1:" || iv || len(aad)_u32_be || aad || len(ciphertext)_u32_be || ciphertext)[0:16]`；
   - 线缆加密载荷为 `ciphertext || tag(16B)`，认证成功后双端控制与数据帧均强制置位 `flags.bit1=encrypted` 经由密封器加解密，拒绝未加密明文帧与序号回退重放；全链路 Python 标准库与嵌入式 C99 零外部加密库即可逐字节互通。
   - **选型演进说明**：相较早期草案拟采用且需强依赖外部 `cryptography` 库的 `AES-256-GCM` 方案，当前冻结的 `bb-ble-seal-v1` 采用纯标准库零外部依赖的 `HMAC-SHA256-CTR + HMAC-SHA256-128` 认证加密，并在每次握手时强制混入双端随机数彻底根除跨会话密钥与随机数复用，同时消除移动端与嵌入式工具链对第三方 C 加密扩展的构建依赖。
