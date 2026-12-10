# BotBod 自主手机蓝牙伴侣中继核

本模块是 **BotBod** 面向超低功耗蓝牙物理挂件（`firmware/botbod-zephyr/`）的纯自主手机/树莓派伴侣中继核，完整实现 **`BBP-BLE/1.0 ↔ BBP-Lite/1.0`** 双协议闭环：

- 下行侧：严格对齐 `spec/bbp-ble/v1/` 与 `spec/test-vectors/vectors/bbp_ble_frames.json`，通过 BotBod 自主 128 位 GATT 服务 UUID、4 字节网络序紧凑二进制帧、`bb-ble-auth-v1` 双向设备证明与 `bb-ble-seal-v1`（AES-256-GCM）会话载荷密封与物理挂件通信。
- 上行侧：严格对齐 `spec/bbp-lite/v1/` 与 `spec/test-vectors/vectors/bbp_lite_primitives.json`，将挂件事件、离线/实时语音流、物理审批决策与智能体切换封装为标准 `BBP-Lite/1.0` JSON 控制信封及 16 字节大端定长二进制音频帧，直连 BotBod 自托管中枢。

## 核心架构与安全防线

1. **严格物理空口与协议校验（`constants.py` / `framing.py` / `gatt.py`）**：
   - 强制校验广播前缀 `"BotBod-"`、自主主服务 `bb010001-426f-7442-6f64-000000000001` 与控制/数据/诊断三特征 UUID；
   - 强制协商 `ATT_MTU >= 100`，单帧长度严格不超过 `min(ATT_MTU - 3, 244)`，并拦截魔数错误、版本错误、非法帧类型与保留标志位非零帧。
2. **双向身份证明与会话加密（`auth.py` / `session_seal.py`）**：
   - `bb-ble-auth-v1`：纯标准库 RFC 5869 `HKDF-SHA256` 派生 32 字节 `auth_key`，双端均以 `hmac.compare_digest` 恒定时间比对 32 字节证明标签；外设证明校验失败立即拒绝解锁且严禁下发伴侣确认帧。
   - `bb-ble-seal-v1`：`HKDF-SHA256` 派生 `seal_key`，标准 `AES-256-GCM` 固定 12 字节 IV（`direction_4b || seq_u64_be`）与 `device_id:header_4b` AAD 绑定，防重放、防错序、防跨设备篡改。
3. **离线录音三层校验防丢与实时推键抢占（`storage.py` / `relay.py`）**：
   - 离线音频同步严格执行三层校验（精确总长、帧边界整除、编码同步边界）+ `os.fsync`/`os.replace` 原子落盘 + `BBP-Lite/1.0` 中枢送达确认，全部通过后才下发 `queue_ack(ACK_CLEAR)`；
   - 任意断连、校验失败、中继失败或途中收到 `ptt_press` 推键手势，均严禁清空挂件端离线录音，并优先采集转发实时推键语音流。
4. **物理审批闭环与故障闭锁（`hub_relay.py` / `relay.py`）**：
   - 支持将中枢待审批提示下发挂件并回收 `approval_approve`/`approval_deny` 物理决策；一旦决策时间戳超出 `expires_at_ms`，伴侣与中枢均强制按 `timeout_fail_closed` 闭锁拒绝。

## 模块结构

- `constants.py` & `exceptions.py`：`BBP-BLE/1.0` 与 `BBP-Lite/1.0` 常量、UUID、枚举与分层异常。
- `framing.py`：4 字节定长网络序空口帧编解码、10 种帧载荷编解码与音频分片重组器。
- `auth.py`：`bb-ble-auth-v1` 纯标准库 HKDF-SHA256 双向设备证明状态机。
- `session_seal.py`：`bb-ble-seal-v1` AES-256-GCM 会话载荷密封与单调序号防重放引擎。
- `storage.py`：离线录音三层完整性校验与原子落盘存储。
- `gatt.py` & `virtual_peripheral.py`：抽象异步 GATT 客户端、内存物理管道与 `BBP-BLE/1.0` 虚拟挂件外设。
- `hub_relay.py` & `relay.py`：`BbpLiteHubRelay` 自主中枢中继客户端与伴侣核心状态机引擎。

## 运行测试与静态检查

```bash
.venv/bin/ruff check companion
.venv/bin/pytest companion -v
```
