# 字节小豆适配器（`bytedance-xiaodou`）

## 定位与成熟度说明

本插件是 BotBod 北向适配器生态中的 **混合过渡桥接型（`bridge-hybrid`）** 适配器，严格遵守 `Adapter-ABI/1.0` 契约规范，将实体硬件终端的交互请求安全路由至用户自行配置的合规开放协作通道，并将云端回复、交互卡片与物理审批控制映射回中枢事件总线。

为保障系统长期可演进性，本适配器将全部外部平台协议封装在抽象基类 `XiaodouTransport` 之后：

- **当前合法过渡通道**：
  - `FeishuTransport`：对接飞书开放平台应用接口与事件回调；
  - `DingTalkTransport`：对接钉钉开放平台机器人与事件回调；
  - 通过配置 `transport_mode`（`feishu` / `dingtalk`）即可无缝切换，核心适配器生命周期与事件格式保持完全一致。
- **未来官方演进预留位**：
  - 内置 `OpenConnectorReservedTransport` 占位传输实现；待官方开放连接器或远端物理连接协议正式发布后，仅需替换传输实现类即可零迁移升级，不改中枢代码与硬件接口。

## 合规与安全边界声明

1. **严禁封闭客户端逆向**：本适配器严格仅使用开放平台公开标准接口与用户自主申请的应用凭据，绝不包含任何封闭客户端抓包、逆向分析、设备指纹伪造或私有请求头模拟逻辑。
2. **出站主机白名单**：所有外部请求均受严格主机白名单校验保护，默认仅放行对应开放平台官方域名，本地测试或仿真环境须显式声明 `allowed_hosts` 才会放行。
3. **凭据只写与全链路脱敏**：`manifest.json` 中全部密钥与令牌字段（`app_secret`、`verification_token`、`encrypt_key`、`signing_secret`、`access_token`、`refresh_token`、`client_secret`、`robot_secret`、`corp_secret` 等）均标记 `"writeOnly": true`；任何日志、错误信封、健康详情与事件负载均经过扩展脱敏过滤，绝不输出明文凭据。
4. **未配置凭据安全隔离**：缺少有效凭据时插件仍可安全加载，`health_check()` 返回隔离不可用状态，绝不拖垮其他已加载适配器。
5. **物理审批硬阻断**：当硬件终端提交拒绝、超时或取消审批裁决时，适配器立即中止关联待发业务消息，确保外部业务发送端点零调用，仅向传输层同步审批中止状态。

## 核心配置说明

| 配置键 | 类型 | 默认值 | 说明 |
|---|---|---|---|
| `transport_mode` | 枚举 | `"feishu"` | 可选 `"feishu"`、`"dingtalk"` 或预留 `"open_connector"` |
| `max_device_text_bytes` | 整数 | `2048` | 硬件侧回复最大 UTF-8 字节预算（范围 `128..32768`），超长正文安全截断并附带 `...[已截断]` |
| `timeout_s` | 浮点数 | `10.0` | 出站开放平台 HTTP 请求超时时间（秒） |
| `timestamp_tolerance_seconds` | 整数 | `300` | 入站回调时间戳防重放容差窗口（秒） |
| `dedup_ttl_seconds` | 浮点数 | `300.0` | 基于事件标识的幂等去重缓存窗口（秒） |
| `allowed_hosts` | 字符串数组 | `[]` | 显式放行的出站主机白名单（仅测试桩或私有部署开放网关使用） |
| `feishu` | 对象 | `{}` | 飞书开放平台配置（含 `app_id`、`app_secret`、`chat_id`、`verification_token`、`encrypt_key` 等） |
| `dingtalk` | 对象 | `{}` | 钉钉开放平台配置（含 `app_key`、`app_secret`、`robot_code`、`open_conversation_id`、`signing_secret` 等） |

## 开放通道过渡原理

1. **派活出站**：`dispatch_turn()` 校验输入模态与审批状态后，经 `XiaodouTransport.send_message()` 获取并缓存租户访问令牌（内置并发互斥锁单飞保护）；遇到 HTTP `401` 或平台令牌过期业务码时自动清除缓存、单飞刷新并**精确单次重试**；若刷新及重试均失败，则映射标准 `AUTH_EXPIRED` / `AUTH_INVALID` 并严格脱敏。
2. **入站验证与去重**：`handle_inbound_callback()` 严格按照“挑战校验 / 签名与时间窗校验 -> 平台分命名空间事件幂等去重 -> 文本与交互卡片转换”顺序执行；错令牌、错签名或超窗请求均返回 HTTP `401` 等效异常且不污染去重缓存。
3. **卡片降级与长度裁剪**：若外部交互卡片结构残缺或含损坏 JSON 字符串，适配器安全捕获异常并向 `EventSink` 发射中文文本降级提示，绝不崩溃事件总线；超长文本回复通过 UTF-8 字节安全截断至设备允许预算。

## 本地开发与验证

在仓库根目录执行以下指令即可完成单元测试、代码风格检查与合规扫描：

```bash
.venv/bin/pytest adapters/bytedance-xiaodou -v
.venv/bin/ruff check adapters/bytedance-xiaodou
.venv/bin/python scripts/check_compliance.py --root . --format json
```
